"""Repository history import: Razor (.razor) comment extraction."""

from __future__ import annotations

from mira.registry.repository_history import (
    candidate_passages,
    comment_spans,
    file_kind,
    language_of,
    skip_reason,
)

COUNTER = """\
@page "/counter"
@* Decision: keep the counter page public because support links to it. *@
<h1>Counter</h1>
<!-- Decision: use a plain button; the design system button breaks prerendering. -->
<button @onclick="Increment">Click me</button>
<p>Contact: team@code.example.com</p>

@code {
    // Decision: start at zero because the analytics baseline expects it.
    private int count = 0;
    private string template = "{ // not a comment }";

    /* Decision: no debounce, since clicks are counted server-side. */
    private void Increment()
    {
        if (count < 10) { count++; }
    }
}

<p>@* trailing note *@</p>

@functions {
    // Rationale: helpers stay local to this component.
    private static string Label() => "x";
}
"""


def _comments(text: str) -> list[tuple[str, int]]:
    return [(text[s:e].strip(), line) for s, e, line in sorted(comment_spans(text, "razor"))]


def test_razor_files_are_code_with_razor_language() -> None:
    assert language_of("Pages/Counter.razor") == "razor"
    assert file_kind("Pages/Counter.razor") == "code"


def test_razor_html_and_code_block_comments_with_lines() -> None:
    assert _comments(COUNTER) == [
        ("Decision: keep the counter page public because support links to it.", 2),
        ("Decision: use a plain button; the design system button breaks prerendering.", 4),
        ("Decision: start at zero because the analytics baseline expects it.", 9),
        ("Decision: no debounce, since clicks are counted server-side.", 13),
        ("trailing note", 20),
        ("Rationale: helpers stay local to this component.", 23),
    ]


def test_markup_outside_code_blocks_is_not_read_as_csharp() -> None:
    text = '<a href="https://example.com/a//b">link</a>\n<p>/* not a comment */</p>\n'
    assert comment_spans(text, "razor") == []


def test_unclosed_razor_comment_and_code_block_do_not_raise() -> None:
    text = "@code {\n    // Decision: unfinished block\n    private int x;\n@* open"
    comments = [c for c, _ in _comments(text)]
    assert "Decision: unfinished block" in comments


def test_razor_decisions_are_nominated() -> None:
    quotes = [p.text for p in candidate_passages(COUNTER, "Pages/Counter.razor")]
    assert any("keep the counter page public" in q for q in quotes)
    assert any("start at zero" in q for q in quotes)
    assert any("no debounce" in q for q in quotes)


def test_nuget_lockfile_is_skipped() -> None:
    assert skip_reason("src/App/packages.lock.json") == "lockfile_or_minified"
