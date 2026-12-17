"""The Git rule resolver: scope, links, caps and gaps. Pure, so no fakes needed."""

from __future__ import annotations

from mira.registry.repo_rules import resolve as r
from mira.registry.repo_rules.resolve import Budget, TreeEntry


def tree_of(texts: dict[str, str], **modes: str) -> dict[str, TreeEntry]:
    return {
        path: TreeEntry(f"sha-{abs(hash((path, text))) % 10**8}", modes.get(path, "100644"))
        for path, text in texts.items()
    }


def build(texts: dict[str, str], extra: dict[str, str] | None = None, **modes: str) -> r.RuleSet:
    files = {**texts, **(extra or {})}
    tree = tree_of(files, **modes)
    agents, claude, _ = r.rule_files(tree)
    read = {p: files[p] for p in agents + claude if p in files}
    for p in r.documents_to_read(tree, read):
        read[p] = files[p]
    return r.build("rev1", tree, read)


REPO = {
    "AGENTS.md": "# Rules\n\n- Every change needs a test.\n- Keep functions small.\n",
    "api/AGENTS.md": "- Validate every request body.\n",
    "api/v2/AGENTS.md": "- Version every endpoint.\n",
    "web/AGENTS.md": "- Use the shared button component.\n",
    "api/handler.py": "x = 1\n",
    "api/v2/route.py": "y = 2\n",
    "web/app.tsx": "z\n",
    "README.md": "readme\n",
}


def paths_of(ruleset: r.RuleSet, path: str) -> list[str]:
    return [s.path for s, _ in r.applicable(ruleset, [path])]


def test_root_applies_everywhere_and_nested_only_below_its_folder():
    rs = build(REPO)
    assert paths_of(rs, "README.md") == ["AGENTS.md"]
    assert paths_of(rs, "api/handler.py") == ["AGENTS.md", "api/AGENTS.md"]
    assert paths_of(rs, "api/v2/route.py") == ["AGENTS.md", "api/AGENTS.md", "api/v2/AGENTS.md"]


def test_sibling_folders_never_share_rules():
    rs = build(REPO)
    assert "web/AGENTS.md" not in paths_of(rs, "api/handler.py")
    assert "api/AGENTS.md" not in paths_of(rs, "web/app.tsx")
    # A folder whose name starts like another is still a sibling.
    rs = build({**REPO, "apiary/AGENTS.md": "- Bees.\n", "apiary/x.py": ""})
    assert "apiary/AGENTS.md" not in paths_of(rs, "api/handler.py")
    assert "api/AGENTS.md" not in paths_of(rs, "apiary/x.py")


def test_mixed_directory_diff_labels_each_rule_file_with_the_files_it_covers():
    rs = build(REPO)
    blocks, gaps = r.prompt_blocks(rs, ["web/app.tsx", "api/handler.py"], Budget())
    titles = [b["title"] for b in blocks]
    assert titles == [
        "Repository rules from `AGENTS.md` (applies to the whole repository)",
        "Repository rules from `api/AGENTS.md` (applies to files under `api/`)",
        "Repository rules from `web/AGENTS.md` (applies to files under `web/`)",
    ]
    assert "Changed files it covers: `api/handler.py`" in blocks[1]["content"]
    assert "web/app.tsx" not in blocks[1]["content"]
    assert "Changed files it covers: `web/app.tsx`" in blocks[2]["content"]
    assert gaps == []


def test_rules_have_plain_titles_sections_and_lines():
    rs = build(REPO)
    root = [x for x in rs.rules if x.path == "AGENTS.md"]
    assert [(x.title, x.section, x.line) for x in root] == [
        ("Every change needs a test", "Rules", 3),
        ("Keep functions small", "Rules", 4),
    ]
    long = build({"AGENTS.md": "- " + "word " * 40 + "end.\n"})
    assert long.rules[0].title.endswith("…") and len(long.rules[0].title) <= 91


def test_build_is_deterministic():
    a = build(REPO)
    b = build(dict(reversed(list(REPO.items()))))
    assert a.to_json() == b.to_json()
    assert r.RuleSet.from_json(a.to_json()).to_json() == a.to_json()


def test_fenced_code_is_not_a_rule_or_a_link():
    rs = build(
        {
            "AGENTS.md": "- Real rule.\n\n```\n- not a rule\nRead [x](docs/x.md)\n```\n",
            "docs/x.md": "# X\nbody\n",
        }
    )
    assert [x.title for x in rs.rules] == ["Real rule"]
    assert rs.links == []


# ── links ───────────────────────────────────────────────────────────────

LINKS = {
    "AGENTS.md": (
        "- Record decisions. Full rule: [registry](docs/registry.md).\n"
        "- Read the [migration guide](docs/migrations.md) before editing schemas.\n"
        "- Before deriving numbers, read the [definitions](docs/defs.md) and `docs/periods.md`.\n"
        "- Logging is covered elsewhere. See the [logging guide](docs/logging.md).\n"
        "- API rules live in [the API file](api/AGENTS.md).\n"
        "- Background: [vendor docs](https://example.com/docs).\n"
        '- Box rules in [`docs/box.md`](docs/box.md) § "Agent rules".\n'
        "- Read `docs/numbered.md` §2 before touching totals.\n"
    ),
    "api/AGENTS.md": "- Validate input.\n",
    "docs/registry.md": "# Registry\nWrite every decision.\n",
    "docs/migrations.md": "# Migrations\nOne head only.\n",
    "docs/defs.md": "# Definitions\nUse the registry.\n",
    "docs/periods.md": "# Periods\nWeeks start Monday.\n",
    "docs/logging.md": "# Logging\nNo PII.\n",
    "docs/box.md": "# Box\n\n## Setup\nsetup\n\n## Agent rules\nNo sudo.\n\n## Other\nother\n",
    "docs/numbered.md": "# Doc\n\n## 1. Intro\nintro\n\n## 2. Totals\nSum in cents.\n\n### 2.1 Detail\nd\n\n## 3. End\nend\n",
}


def test_links_are_classified_as_instruction_illustrative_scope_or_external():
    rs = build(LINKS)
    kinds = {(link.resolved or link.target): link.kind for link in rs.links}
    assert kinds["docs/registry.md"] == "instruction"  # "Full rule:"
    assert kinds["docs/migrations.md"] == "instruction"  # starts with "Read"
    assert kinds["docs/defs.md"] == "instruction"  # "Before ..., read"
    assert kinds["docs/periods.md"] == "instruction"  # same clause, backticked path
    assert kinds["docs/logging.md"] == "illustrative"  # "See ..."
    assert kinds["api/AGENTS.md"] == "scope"
    assert kinds["https://example.com/docs"] == "external"
    assert kinds["docs/box.md"] == "instruction"  # "rules in"


def test_instruction_links_are_read_with_the_linking_files_scope_and_illustrative_ones_are_not():
    rs = build(LINKS)
    read = {s.key: s for s in rs.sources if s.kind == "reference"}
    assert set(read) == {
        "docs/registry.md",
        "docs/migrations.md",
        "docs/defs.md",
        "docs/periods.md",
        "docs/box.md#Agent rules",
        "docs/numbered.md#2",
    }
    assert all(s.scopes == ("",) for s in read.values())
    assert read["docs/registry.md"].via == ("AGENTS.md:1",)
    # A scope pointer is not imported into the root scope.
    assert [s.path for s, _ in r.applicable(rs, ["README.md"]) if s.path == "api/AGENTS.md"] == []


def test_named_and_numbered_sections_read_only_that_section():
    rs = build(LINKS)
    read = {s.key: s for s in rs.sources}
    assert read["docs/box.md#Agent rules"].text == "## Agent rules\nNo sudo."
    assert read["docs/box.md#Agent rules"].line == 6
    numbered = read["docs/numbered.md#2"].text
    assert numbered.startswith("## 2. Totals") and "### 2.1 Detail" in numbered
    assert "3. End" not in numbered


def test_anchor_links_use_github_slugs():
    rs = build(
        {
            "AGENTS.md": "- Read [this](docs/a.md#the-rule-set).\n",
            "docs/a.md": "# A\n\n## The Rule-Set\nkeep\n\n## Next\nno\n",
        }
    )
    (source,) = [s for s in rs.sources if s.kind == "reference"]
    assert source.text == "## The Rule-Set\nkeep"


def test_reference_style_links_and_relative_paths_resolve():
    rs = build(
        {
            "svc/AGENTS.md": "- Follow the [guide][g].\n\n[g]: ../docs/guide.md\n",
            "docs/guide.md": "# Guide\nbe nice\n",
        }
    )
    (source,) = [s for s in rs.sources if s.kind == "reference"]
    assert source.path == "docs/guide.md"
    assert source.scopes == ("svc",)
    assert paths_of(rs, "other/x.py") == []
    assert paths_of(rs, "svc/x.py") == ["svc/AGENTS.md", "docs/guide.md"]


def test_claude_shim_import_is_not_counted_twice_and_other_imports_are_read():
    rs = build(
        {
            "AGENTS.md": "- Root rule.\n",
            "CLAUDE.md": "@AGENTS.md\n\n## Claude Code\nShim only.\n",
            "tools/CLAUDE.md": "@../docs/tools.md\n",
            "docs/tools.md": "- Tools rule.\n",
        }
    )
    assert [(s.path, s.kind, s.scopes) for s in rs.sources] == [
        ("AGENTS.md", "agents", ("",)),
        ("docs/tools.md", "import", ("tools",)),
    ]
    assert [x.title for x in rs.rules] == ["Root rule", "Tools rule"]


# ── gaps ────────────────────────────────────────────────────────────────


def reasons(rs: r.RuleSet) -> dict[str, str]:
    return {g.target: g.reason for g in rs.gaps}


def test_missing_outside_symlink_section_and_non_markdown_targets_are_reported():
    rs = build(
        {
            "AGENTS.md": (
                "- Read [gone](docs/gone.md).\n"
                "- Read [up](../../etc/passwd.md).\n"
                "- Read [link](docs/link.md).\n"
                "- Read [part](docs/a.md#no-such-part).\n"
                "- Read [code](src/rules.py).\n"
            ),
            "docs/link.md": "target",
            "docs/a.md": "# A\n",
            "src/rules.py": "",
        },
        **{"docs/link.md": r.SYMLINK_MODE},
    )
    got = reasons(rs)
    assert got["docs/gone.md"] == r.GAP_MISSING
    assert got["../../etc/passwd.md"] == r.GAP_OUTSIDE
    assert got["docs/link.md"] == r.GAP_SYMLINK
    assert got["docs/a.md#no-such-part"] == r.GAP_SECTION
    assert got["src/rules.py"] == r.GAP_NOT_MARKDOWN
    assert [s.path for s in rs.sources] == ["AGENTS.md"]
    assert all(g.describe() for g in rs.gaps)


def test_symlinked_rule_file_is_not_read():
    rs = build(
        {"AGENTS.md": "- a\n", "lib/AGENTS.md": "- b\n"}, **{"lib/AGENTS.md": r.SYMLINK_MODE}
    )
    assert [s.path for s in rs.sources] == ["AGENTS.md"]
    assert reasons(rs)["lib/AGENTS.md"] == r.GAP_SYMLINK


def test_depth_cap_lists_what_a_linked_document_points_to_and_cycles_stop():
    rs = build(
        {
            "AGENTS.md": "- Read [a](docs/a.md).\n",
            "docs/a.md": "# A\nRead [b](b.md) first.\nRead [back](../AGENTS.md).\nRead [self](a.md).\n",
            "docs/b.md": "# B\nnever read\n",
        }
    )
    assert [s.path for s in rs.sources] == ["AGENTS.md", "docs/a.md"]
    depth = {g.target for g in rs.gaps if g.reason == r.GAP_DEPTH}
    assert depth == {"docs/b.md", "docs/a.md"}
    assert all("never read" not in s.text for s in rs.sources)


def test_reference_size_cap_truncates_and_reports_what_it_left():
    big = "# Big\n" + ("x" * (r.REFERENCE_CHAR_CAP + 100))
    rs = build({"AGENTS.md": "- Read [big](big.md).\n", "big.md": big})
    (ref,) = [s for s in rs.sources if s.kind == "reference"]
    assert len(ref.text) == r.REFERENCE_CHAR_CAP
    (gap,) = rs.gaps
    assert gap.reason == r.GAP_TRUNCATED and "106 characters" in gap.detail


def test_budget_gaps_name_what_a_review_did_not_show():
    texts = {"AGENTS.md": "- " + "a" * 900 + "\n", "lib/AGENTS.md": "- " + "b" * 900 + "\n"}
    rs = build(texts)
    blocks, gaps = r.prompt_blocks(rs, ["lib/x.py"], Budget(rule_files=1000, linked_documents=0))
    assert len(blocks) == 1
    assert [(g.target, g.reason, g.detail) for g in gaps] == [
        ("lib/AGENTS.md", r.GAP_BUDGET, "not shown")
    ]
    assert r.gaps_for(rs, ["lib/x.py"]) == []


def test_whole_repository_text_shown_is_the_same_whatever_changes():
    texts = {
        "AGENTS.md": "- " + "a" * 700 + "\n",
        "z/AGENTS.md": "- " + "z" * 700 + "\n",
        "AGENTS2": "",
    }
    rs = build(texts)
    budget = Budget(rule_files=1000, linked_documents=0)
    visible = r.root_visible_text(rs, budget)
    for paths in (["x.py"], ["z/x.py"], ["x.py", "z/y.py"]):
        blocks, _ = r.prompt_blocks(rs, paths, budget)
        assert blocks[0]["content"].startswith(visible[0].text)


def test_budget_from_env():
    budget = Budget.from_env(
        {"MIRA_REPOSITORY_RULE_CHARS": "123", "MIRA_REPOSITORY_RULE_LINK_CHARS": "bad"}
    )
    assert budget == Budget(rule_files=123, linked_documents=Budget().linked_documents)


# ── review follow-ups ───────────────────────────────────────────────────


def test_unreadable_instruction_links_inside_a_linked_document_are_gaps():
    rs = build(
        {"AGENTS.md": "Read [a](docs/a.md).\n", "docs/a.md": "# A\n\nRead [gone](docs/gone.md).\n"}
    )
    (gap,) = [g for g in rs.gaps if g.target == "docs/gone.md"]
    assert gap.reason == r.GAP_MISSING and gap.path == "docs/a.md" and gap.line == 3
    assert gap.scopes == ("",)  # the linking rule file's scope


def test_two_anchors_into_one_file_on_one_line_are_both_read():
    rs = build(
        {
            "AGENTS.md": "Read [one](docs/a.md#one) and [two](docs/a.md#two).\n",
            "docs/a.md": "# One\n\nFirst.\n\n# Two\n\nSecond.\n",
        }
    )
    keys = {s.key for s in rs.sources if s.kind == "reference"}
    assert keys == {"docs/a.md#one", "docs/a.md#two"}


def test_a_repeated_heading_anchor_reads_the_matching_occurrence():
    rs = build(
        {
            "AGENTS.md": "Read [second](docs/a.md#the-rule-1).\n",
            "docs/a.md": "## The Rule\n\nFirst.\n\n## The Rule\n\nSecond.\n",
        }
    )
    (source,) = [s for s in rs.sources if s.kind == "reference"]
    assert source.text == "## The Rule\n\nSecond." and source.line == 5
    assert not [g for g in rs.gaps if g.reason == r.GAP_SECTION]


def test_a_claude_import_of_an_agents_file_that_already_applies_is_not_doubled():
    rs = build({"AGENTS.md": "- Root rule.\n", "pkg/CLAUDE.md": "@AGENTS.md\n"})
    assert [s.path for s in rs.sources] == ["AGENTS.md"]
    blocks, _ = r.prompt_blocks(rs, ["pkg/x.py"], Budget())
    assert sum(str(b).count("Root rule") for b in blocks) == 1
    # An AGENTS.md that does not cover the importing folder is still imported.
    rs = build({"web/AGENTS.md": "- Web rule.\n", "pkg/CLAUDE.md": "@../web/AGENTS.md\n"})
    assert [s.scopes for s in rs.sources if s.path == "web/AGENTS.md" and s.kind == "import"] == [
        ("pkg",)
    ]


def test_heading_anchors_follow_githubs_occupancy_rule():
    doc = "## Install\n\nA.\n\n## Install 1\n\nB.\n\n## Install\n\nC.\n"
    rs = build(
        {
            "AGENTS.md": "Read [b](docs/a.md#install-1).\nRead [c](docs/a.md#install-2).\n",
            "docs/a.md": doc,
        }
    )
    read = {s.key: s for s in rs.sources if s.kind == "reference"}
    assert read["docs/a.md#install-1"].text == "## Install 1\n\nB."
    assert read["docs/a.md#install-1"].line == 5
    assert read["docs/a.md#install-2"].text == "## Install\n\nC."
    assert read["docs/a.md#install-2"].line == 9
    foo = "## Foo\n\nA.\n\n## Foo\n\nB.\n\n## Foo 1\n\nC.\n"
    assert r.section_text(foo, "foo-1-1", by_slug=True) == ("## Foo 1\n\nC.", 9)
    assert r.section_text(foo, "foo-1", by_slug=True) == ("## Foo\n\nB.", 5)


def test_an_illustrative_mention_does_not_hide_a_later_instruction_on_the_line():
    rs = build(
        {
            "AGENTS.md": "See [the guide](docs/guide.md); read [the guide](docs/guide.md) first.\n",
            "docs/guide.md": "- Guide rule.\n",
        }
    )
    assert [s.path for s in rs.sources if s.kind == "reference"] == ["docs/guide.md"]
