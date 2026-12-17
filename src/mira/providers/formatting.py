"""Markdown formatting for review comments — shared across providers.

GitHub and GitLab both render the same Markdown (category badge, severity,
``suggestion`` blocks), so the comment body builders live here rather than in
either provider. Provider-specific concerns (how a comment is *posted*) stay in
the provider classes.
"""

from __future__ import annotations

import html
import re

from mira.core.attention import has_attention_label
from mira.models import KeyIssue, ReviewComment, Severity
from mira.review_text import is_ci_config_path, strip_check_status

# Heading on the review summary comment. Older posts used the legacy heading;
# callers that recognize a summary must accept both.
REVIEW_SUMMARY_HEADING = "**Kory Source Review Summary**"
LEGACY_REVIEW_SUMMARY_HEADINGS = ("**Mira Review Summary**",)

_CATEGORY_DISPLAY: dict[str, tuple[str, str]] = {
    "bug": ("\U0001f41b", "Bug"),
    "security": ("\U0001f512", "Security issue"),
    "performance": ("⚡", "Performance"),
    "error-handling": ("⚠️", "Error Handling"),
    "race-condition": ("\U0001f3c1", "Race Condition"),
    "resource-leak": ("\U0001f4a7", "Resource Leak"),
    "maintainability": ("\U0001f527", "Refactor suggestion"),
    "style": ("\U0001f3a8", "Style"),
    "clarity": ("\U0001f4dd", "Clarity"),
    "configuration": ("⚙️", "Configuration"),
    "other": ("\U0001f4cc", "Note"),
}

_SEVERITY_BADGE: dict[Severity, str] = {
    Severity.BLOCKER: "\U0001f6d1 Blocker — must fix before merge",
    Severity.WARNING: "⚠️ Warning",
    Severity.SUGGESTION: "\U0001f4a1 Suggestion",
    Severity.NITPICK: "\U0001f4ac Nitpick",
}

_LABEL_TO_CATEGORY = {label: cat for cat, (_, label) in _CATEGORY_DISPLAY.items()}
_CATEGORY_EMOJI_TO_NAME = {emoji: cat for cat, (emoji, _) in _CATEGORY_DISPLAY.items()}
_SEVERITY_EMOJI_MAP: dict[str, str] = {
    "\U0001f6d1": "blocker",
    "⚠️": "warning",
    "⚠": "warning",
    "\U0001f4a1": "suggestion",
    "\U0001f4ac": "nitpick",
}

_CATEGORY_LINE_RE = re.compile(r"^(\S+)\s+\*\*([^*]+)\*\*\s*$")
_BOLD_LINE_RE = re.compile(r"^\*\*([^*\n]+)\*\*\s*$")


def parse_bot_comment_metadata(body: str) -> dict[str, str]:
    """Extract category, severity, and title from a bot review-comment body.

    The bot formats comments as:
        **{Category Label}**
        {severity-emoji} {severity label}

        **{Title}**

        {body...}

    Older comments led the category line with an emoji; both forms parse.

    Returns a dict with keys 'category', 'severity', 'title'. Missing fields
    default to empty string. Safe on malformed input.
    """
    category = ""
    severity = ""
    title = ""

    for raw in body.split("\n"):
        line = raw.strip()
        if not line:
            continue

        if not category:
            m = _CATEGORY_LINE_RE.match(line)
            if m:
                emoji, label = m.group(1), m.group(2).strip()
                if label in _LABEL_TO_CATEGORY:
                    category = _LABEL_TO_CATEGORY[label]
                    continue
                if emoji in _CATEGORY_EMOJI_TO_NAME:
                    category = _CATEGORY_EMOJI_TO_NAME[emoji]
                    continue
            # New format: a plain bold line whose label names a known category.
            mb = _BOLD_LINE_RE.match(line)
            if mb and mb.group(1).strip() in _LABEL_TO_CATEGORY:
                category = _LABEL_TO_CATEGORY[mb.group(1).strip()]
                continue

        if not severity:
            matched = False
            for emoji, sev in _SEVERITY_EMOJI_MAP.items():
                if line.startswith(emoji):
                    severity = sev
                    matched = True
                    break
            if matched:
                continue

        if not title:
            m = _BOLD_LINE_RE.match(line)
            if m:
                title = m.group(1).strip()

        if category and severity and title:
            break

    return {"category": category, "severity": severity, "title": title}


def is_review_summary_body(body: str) -> bool:
    """True when ``body`` is a current or previously posted review summary."""
    text = body or ""
    return any(
        heading in text for heading in (REVIEW_SUMMARY_HEADING, *LEGACY_REVIEW_SUMMARY_HEADINGS)
    )


def format_key_issues(key_issues: list[KeyIssue]) -> str:
    """Format key issues as fix instructions for the agent reading the review."""
    rows: list[str] = []
    for ki in key_issues:
        issue = strip_check_status(ki.issue, keep_file_defects=is_ci_config_path(ki.path))
        if not issue.strip() or has_attention_label(issue):
            continue
        rows.append(f"| :red_circle: | {issue} | `{ki.path}:{ki.line}` |")
    if not rows:
        return ""
    lines = [
        "",
        "",
        "### Key Issues",
        "",
        "Handle each row before the other findings. The location is the file and line to change.",
        "",
        "| | Fix | Location |",
        "|---|---|---|",
        *rows,
    ]
    return "\n".join(lines)


_FENCE_RE = re.compile(r"^(`{3,})")


def _strip_suggestion_fences(text: str) -> str:
    """Remove wrapping triple-backtick fences the LLM may add to suggestion code.

    The suggestion content is placed inside a ```suggestion``` fence by the
    caller, so any fences inside the content itself would break rendering. We
    strip a leading fence line, a trailing fence line, and any stray
    backtick-only lines in the middle.
    """
    lines = text.split("\n")
    if lines and _FENCE_RE.match(lines[0].strip()):
        lines = lines[1:]
    if lines and _FENCE_RE.match(lines[-1].strip()):
        lines = lines[:-1]
    lines = [ln for ln in lines if not re.fullmatch(r"`{3,}\s*", ln.strip())]
    return "\n".join(lines)


def _close_open_fences(parts: list[str]) -> None:
    """If the accumulated body has an unclosed code fence, close it."""
    open_fence = False
    for part in parts:
        for line in part.split("\n"):
            if _FENCE_RE.match(line.strip()):
                open_fence = not open_fence
    if open_fence:
        parts.append("```")


def _location(comment: ReviewComment) -> str:
    if comment.end_line and comment.end_line > comment.line:
        return f"{comment.path}:{comment.line}-{comment.end_line}"
    return f"{comment.path}:{comment.line}"


ATTENTION_NOTE = "\u2139\ufe0f For information, does not block:"
_HUMAN_ATTENTION_LINE = re.compile(r"^HUMAN ATTENTION:\s*(.*)$", re.IGNORECASE)


def _hoist_human_attention(*texts: str) -> tuple[str, list[str]]:
    """Move the first ``HUMAN ATTENTION:`` line to the top of the comment.

    A duplicate tag is dropped. Text after the tag on a duplicate line stays,
    so the instruction is not lost.
    """
    attention = ""
    cleaned: list[str] = []
    for text in texts:
        kept: list[str] = []
        for line in (text or "").split("\n"):
            match = _HUMAN_ATTENTION_LINE.match(line.strip())
            if match and not attention:
                rest = match.group(1).strip()
                attention = "HUMAN ATTENTION:" + (f" {rest}" if rest else "")
                continue
            if match and attention:
                rest = match.group(1).strip()
                if rest:
                    kept.append(rest)
                continue
            kept.append(line)
        cleaned.append("\n".join(kept).strip())
    return attention, cleaned


def format_comment_body(
    comment: ReviewComment, bot_name: str = "miracodeai", head_sha: str = ""
) -> str:
    """Format a review comment as fix instructions for the agent that will edit the PR.

    Category, severity, and title stay on the lines parsers already read.
    ``HUMAN ATTENTION:`` is hoisted to the first line when the finding needs a
    human decision, and is posted as a note that does not block. No line asks a
    person to reply to the bot.
    """
    label = _CATEGORY_DISPLAY.get(comment.category, ("\U0001f4cc", "Note"))[1]
    badge = _SEVERITY_BADGE.get(comment.severity, "")
    keep = is_ci_config_path(comment.path)
    title = strip_check_status(comment.title, keep_file_defects=keep)
    body_in = strip_check_status(comment.body or "", keep_file_defects=keep)
    prompt_in = strip_check_status(comment.agent_prompt or "", keep_file_defects=keep)
    suggestion_in = (
        strip_check_status(comment.suggestion, keep_file_defects=keep) if comment.suggestion else ""
    )
    if not any(part.strip() for part in (title, body_in, prompt_in, suggestion_in)):
        return ""
    required = comment.decision_required
    if required:
        # A person must decide it before merge: a Blocker, never a note.
        from mira.registry.required_decisions import clean_text

        attention, cleaned = "", [clean_text(body_in), clean_text(prompt_in)]
        badge = _SEVERITY_BADGE[Severity.BLOCKER]
        title = clean_text(title)
    else:
        attention, cleaned = _hoist_human_attention(body_in, prompt_in)
    if attention:
        # A human-decision finding is never a Blocker.
        badge = _SEVERITY_BADGE[Severity.NITPICK]
    body_text = cleaned[0]
    prompt_text = cleaned[1]

    # Two trailing spaces = a Markdown hard break. GitHub renders a bare
    # newline as a break but GitLab doesn't, so the category and severity
    # would otherwise run together on one line on GitLab.
    parts: list[str] = []
    if attention:
        # A person cannot answer the reviewer here. The finding is a note.
        rest = attention[len("HUMAN ATTENTION:") :].strip()
        parts.append(f"{ATTENTION_NOTE} {rest}".rstrip())
        parts.append("")
    parts.append(f"**{label}**" + ("  " if badge else ""))
    if badge:
        parts.append(badge)
    parts.append("")
    if title.strip():
        parts.append(f"**{title}**")
        parts.append("")
    if required:
        from mira.registry.required_decisions import required_lines

        parts.extend(required_lines(comment, bot_name, head_sha))
        parts.append("")
    parts.append(f"Fix `{_location(comment)}`.")
    if body_text:
        parts.append("")
        parts.append(body_text)

    if suggestion_in.strip():
        clean_suggestion = html.unescape(suggestion_in)
        clean_suggestion = _strip_suggestion_fences(clean_suggestion)
        # Close any unbalanced fence in the body so it doesn't swallow the suggestion.
        _close_open_fences(parts)
        parts.append("")
        parts.append("```suggestion")
        parts.append(clean_suggestion)
        parts.append("```")

    if prompt_text:
        if suggestion_in.strip():
            prompt_text += f"\n\nApply this code change:\n\n{html.unescape(suggestion_in)}"

        # A fenced block (not <pre>) — GitHub 422'd on <pre>-wrapped prompts.
        max_run = 0
        run = 0
        for ch in prompt_text:
            if ch == "`":
                run += 1
                max_run = max(max_run, run)
            else:
                run = 0
        fence = "`" * max(3, max_run + 1)

        parts.append("")
        parts.append("---")
        parts.append("")
        parts.append(
            "<details>\n"
            "<summary>Fix instructions</summary>\n"
            "\n"
            f"{fence}\n{prompt_text}\n{fence}\n"
            "\n"
            "</details>"
        )

    del bot_name
    return "\n".join(parts)
