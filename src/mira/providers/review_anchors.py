"""Which inline review comments GitHub can anchor, and where the rest go.

GitHub resolves a review comment only on a line of the pull request diff: a
right-side line inside one hunk. A comment outside every hunk makes GitHub
reject the whole review with HTTP 422. Such a comment is moved into the
review body instead, with its path, lines, severity and full text.
"""

from __future__ import annotations

from mira.core.diff_parser import parse_diff
from mira.exceptions import DiffParseError
from mira.models import ReviewComment
from mira.providers.formatting import format_comment_body

UNANCHORED_HEADING = "### Findings GitHub could not anchor"

# Right-side line ranges per path: one inclusive (first, last) pair per hunk.
RightRanges = dict[str, list[tuple[int, int]]]


def right_side_ranges(diff_text: str) -> RightRanges | None:
    """Hunk ranges on the new side of ``diff_text``, or None when it cannot be read."""
    try:
        patch = parse_diff(diff_text)
    except DiffParseError:
        return None
    ranges: RightRanges = {}
    for file in patch.files:
        spans = ranges.setdefault(file.path, [])
        for hunk in file.hunks:
            if hunk.target_length > 0:
                spans.append((hunk.target_start, hunk.target_start + hunk.target_length - 1))
    return ranges


def can_anchor(comment: ReviewComment, ranges: RightRanges) -> bool:
    """Whether every line the comment covers sits inside one hunk of its path."""
    first = comment.line
    last = comment.end_line if (comment.end_line and comment.end_line > first) else first
    if first < 1:
        return False
    return any(start <= first and last <= end for start, end in ranges.get(comment.path, []))


def _lines(comment: ReviewComment) -> str:
    if comment.end_line and comment.end_line > comment.line:
        return f"{comment.line}-{comment.end_line}"
    return str(comment.line)


def unanchored_section(comments: list[ReviewComment], bot_name: str, head_sha: str = "") -> str:
    """Markdown for findings posted in the review body instead of inline."""
    entries: list[str] = []
    for comment in comments:
        body = format_comment_body(comment, bot_name=bot_name, head_sha=head_sha)
        if not body.strip():
            continue
        # The body carries the severity badge that parsers already read, so the
        # heading does not repeat it and a Blocker is counted once.
        entries.append(f"#### `{comment.path}` line {_lines(comment)}\n\n{body}")
    if not entries:
        return ""
    return "\n\n".join([UNANCHORED_HEADING, *entries])
