"""Decisions section for one frozen secondary review.

The seat reads the investigate skill's review mode and the review-pr
decisions reference from the pull request's base commit. This module prints
that answer and files each unapproved contradiction or extrapolation as an
inline blocker. It writes no registry objects. A failure leaves the exact
unchecked line and does not raise.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import shutil
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from mira.models import ReviewComment, ReviewResult, Severity
from mira.registry import get_registry
from mira.registry.access import reviewer_context

logger = logging.getLogger(__name__)

UNCHECKED = "Decisions were not checked."
MAX_STEPS = 40

INVESTIGATE_PATH = ".claude/skills/investigate/SKILL.md"
DECISIONS_PATH = ".claude/skills/review-pr/references/decisions.md"
SCRIPT_PATH = ".claude/skills/review-pr/scripts/decisions-summary.mjs"

_BADGE = "🛑 Blocker — must fix before merge"
_MISSING = "(missing from investigate output)"
_INCOMPLETE = "The investigate row was incomplete; a person must check it."
_NEXT_H2 = re.compile(r"^## [^#]")
_ANCHOR = re.compile(r"^(.*):(\d+)$")
_NEWLINES = re.compile(r"[\r\n]+")

_READ_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "explain_pr_decisions",
            "description": (
                "Does this pull request override any prior decisions? Read-only. "
                "Pass repo, pr_number, and expected_head_sha set to the frozen head."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "pr_number": {"type": "integer"},
                    "expected_head_sha": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_context",
            "description": (
                "Claims on a repository's paths, symbols, or concepts, with approval "
                "status. Pass repo, paths, symbols, and concepts. No count cap."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "paths": {"type": "array", "items": {"type": "string"}},
                    "symbols": {"type": "array", "items": {"type": "string"}},
                    "concepts": {"type": "array", "items": {"type": "string"}},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_decisions",
            "description": (
                "Search by concept, file path, or symbol (and optionally words). A word "
                "query matches any word and ranks by how many words match, then by "
                "confidence. Proposals are included and flagged unless status is set. "
                "If has_more is true, more matches exist. Repeat the same search with a "
                "larger limit, up to 100, to retrieve more matches."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "concept": {"type": "string"},
                    "repo": {"type": "string"},
                    "path": {"type": "string"},
                    "symbol": {"type": "string"},
                    "kind": {"type": "string"},
                    "status": {"type": "array", "items": {"type": "string"}},
                    "limit": {"type": "integer"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_decision_chain",
            "description": (
                "The supersession chain through an object, oldest first, retired ones included."
            ),
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
            },
        },
    },
)

_SUBMIT_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_decisions",
        "description": "Submit the one review-mode JSON object. No other prose.",
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {"type": "string"},
                "repo": {"type": "string"},
                "base": {"type": "string"},
                "head": {"type": "string"},
                "registry": {"type": "string"},
                "decision_changes": {"type": "boolean"},
                "summary": {"type": "string"},
                "rows": {"type": ["array", "null"]},
            },
            "required": [],
        },
    },
}

DECISION_TOOLS: list[dict[str, Any]] = [*_READ_TOOLS, _SUBMIT_TOOL]


def review_mode_section(text: str) -> str | None:
    """The ``## Review mode`` section, through the next same-level heading."""
    lines = text.splitlines(keepends=True)
    start = None
    for index, line in enumerate(lines):
        if line.rstrip("\r\n") == "## Review mode":
            start = index
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if _NEXT_H2.match(lines[index]):
            end = index
            break
    section = "".join(lines[start:end])
    if not section.strip():
        return None
    return section


def without_decision_pass(result: ReviewResult) -> ReviewResult:
    """A later head runs this pass again. Keep its blockers out of the engine."""
    return replace(
        result,
        comments=[comment for comment in result.comments if comment.source_pass != "decisions"],
        decisions_section="",
    )


async def attach_review_decisions(
    engine: Any,
    reader: Any,
    snapshot: Any,
    diff_text: str,
    result: ReviewResult,
) -> None:
    """Print the Decisions section onto ``result``. Never raises."""
    try:
        result.decisions_section = UNCHECKED
        await _attach(engine, reader, snapshot, diff_text, result)
    except Exception:
        logger.warning("decision pass failed", exc_info=True)
        with contextlib.suppress(Exception):
            result.decisions_section = UNCHECKED


async def _attach(
    engine: Any,
    reader: Any,
    snapshot: Any,
    diff_text: str,
    result: ReviewResult,
) -> None:
    if reader is None or snapshot is None or getattr(snapshot, "meta", None) is None:
        logger.info("decision pass unchecked reason=no_snapshot")
        return
    base = snapshot.meta.base_sha
    review_mode, decisions = await _skill_texts(reader, base)
    if review_mode is None or decisions is None:
        logger.info("decision pass unchecked reason=missing_skill")
        return
    registry = get_registry(create=False)
    if registry is None:
        logger.info("decision pass unchecked reason=no_registry")
        return
    node = shutil.which("node") is not None
    script: str | None = None
    if node:
        script = await _file_at_base(reader, SCRIPT_PATH, base)
        if not script or not script.strip():
            logger.info("decision pass unchecked reason=missing_script")
            return
    llm = getattr(engine, "llm", None)
    if llm is None or not hasattr(llm, "complete_agentic"):
        logger.info("decision pass unchecked reason=no_seat")
        return
    prompt = _prompt(review_mode, decisions, snapshot, diff_text or "")
    payload = await _ask(llm, prompt, _DecisionReads(registry, snapshot))
    if not isinstance(payload, dict) or payload.get("head") != snapshot.meta.head_sha:
        logger.info("decision pass unchecked reason=no_review_json")
        return
    section, findings = _print(payload, script, node)
    if not section.startswith("## Decisions"):
        result.decisions_section = UNCHECKED
        return
    comments = _blocker_comments(findings, diff_text or "")
    result.comments = [*result.comments, *comments]
    result.decisions_section = section


async def _skill_texts(reader: Any, base: str) -> tuple[str | None, str | None]:
    investigate = await _file_at_base(reader, INVESTIGATE_PATH, base)
    decisions = await _file_at_base(reader, DECISIONS_PATH, base)
    if investigate is None or decisions is None:
        return None, None
    return review_mode_section(investigate), decisions


async def _file_at_base(reader: Any, path: str, base: str) -> str | None:
    try:
        return await reader.file_content(path, base)
    except Exception:
        logger.info("decision pass could not read %s at base", path)
        return None


def _prompt(review_mode: str, decisions: str, snapshot: Any, diff_text: str) -> str:
    meta = snapshot.meta
    facts = {
        "mode": "review",
        "repo": f"{meta.owner}/{meta.repo}",
        "pr_number": meta.number,
        "base": meta.base_sha,
        "head": meta.head_sha,
        "changed_paths": list(snapshot.changed_paths),
        "title": meta.title,
        "body": meta.description,
        "diff": diff_text,
    }
    return (
        review_mode
        + "\n\n"
        + decisions
        + "\n\n"
        + json.dumps(facts, ensure_ascii=False, indent=2)
        + "\n"
    )


class _DecisionReads:
    """The four review-mode reads. Write tools are not implemented."""

    def __init__(self, registry: Any, snapshot: Any) -> None:
        meta = snapshot.meta
        self.registry = registry
        self.access = reviewer_context()
        self.repo = f"{meta.owner}/{meta.repo}"
        self.pr_number = meta.number
        self.head = meta.head_sha

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        try:
            if name == "explain_pr_decisions":
                payload: Any = await self._explain(args)
            elif name == "search_decisions":
                payload = self._search(args)
            elif name == "get_decision_chain":
                payload = self._chain(args)
            elif name == "get_context":
                payload = self._context(args)
            else:
                payload = {"error": "UnknownTool"}
            return json.dumps(payload, default=str)
        except Exception as exc:
            return json.dumps({"error": type(exc).__name__})

    async def _explain(self, args: dict[str, Any]) -> Any:
        from mira.registry.questions import QuestionService

        repo = args.get("repo")
        if not isinstance(repo, str) or repo == "":
            repo = self.repo
        number = args.get("pr_number")
        if number is None or number == "":
            number = self.pr_number
        sent = args.get("expected_head_sha") if "expected_head_sha" in args else None
        if sent in (None, ""):
            expected: str | None = self.head
        else:
            expected = sent if isinstance(sent, str) else str(sent)
        return await QuestionService(self.registry).explain_pr_decisions(
            str(repo),
            int(number),
            self.access,
            expected_head_sha=expected,
        )

    def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = args.get("limit")
        if limit is None or limit == "":
            limit = 20
        items, has_more = self.registry.search_page(
            str(args.get("query") or ""),
            kind=args.get("kind") or None,
            concept=args.get("concept") or None,
            repo=args.get("repo") or None,
            path=args.get("path") or None,
            symbol=args.get("symbol") or None,
            statuses=args.get("status") or None,
            limit=int(limit),
            access=self.access,
            match="any",
        )
        return {"items": items, "has_more": has_more}

    def _chain(self, args: dict[str, Any]) -> Any:
        return self.registry.chain(str(args["id"]), self.access)

    def _context(self, args: dict[str, Any]) -> Any:
        repo = args.get("repo")
        if not isinstance(repo, str) or repo == "":
            repo = self.repo
        return self.registry.context_for_paths(
            str(repo),
            args.get("paths") or [],
            symbols=args.get("symbols") or [],
            concepts=args.get("concepts") or [],
            access=self.access,
        )


async def _ask(llm: Any, prompt: str, reads: _DecisionReads) -> dict[str, Any] | None:
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    try:
        for _step in range(MAX_STEPS):
            message = await llm.complete_agentic(messages, tools=DECISION_TOOLS)
            calls = message.get("tool_calls") or []
            if not calls:
                return None
            submit = _submit_call(calls)
            if submit is not None:
                payload = _parse_json(submit.get("arguments"))
                return payload if isinstance(payload, dict) else None
            messages.append(
                {
                    "role": "assistant",
                    "content": message.get("content") or "",
                    "tool_calls": calls,
                }
            )
            for call in calls:
                function = call.get("function") or {}
                parsed = _parse_json(function.get("arguments"))
                content = await reads.execute(
                    str(function.get("name") or ""),
                    parsed if isinstance(parsed, dict) else {},
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id") or "",
                        "content": content,
                    }
                )
        logger.info("decision pass unchecked reason=step_cap")
        return None
    finally:
        end = getattr(llm, "end_agentic", None)
        if end is not None:
            try:
                await end(messages)
            except Exception:
                logger.warning("decision pass session close failed", exc_info=True)


def _submit_call(calls: list[dict[str, Any]]) -> dict[str, Any] | None:
    for call in calls:
        function = call.get("function") or {}
        if function.get("name") == "submit_decisions":
            return function
    return None


def _parse_json(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None
    return raw


def _print(payload: dict[str, Any], script: str | None, node: bool) -> tuple[str, str]:
    if node:
        if not script:
            return UNCHECKED, ""
        try:
            stdout = _run_node(script, payload)
        except Exception:
            logger.warning("decision summary script failed", exc_info=True)
            return UNCHECKED, ""
        return split_cli(stdout)
    return format_decisions(payload)


def _run_node(script: str, payload: Any) -> str:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "decisions-summary.mjs"
        path.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            ["node", str(path)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    if proc.returncode != 0:
        raise RuntimeError(f"node exited {proc.returncode}")
    return proc.stdout


def split_cli(stdout: str) -> tuple[str, str]:
    """Split printer stdout into the section and the finding blocks."""
    text = stdout[:-1] if stdout.endswith("\n") else stdout
    marker = "\n\n" + _BADGE
    index = text.find(marker)
    if index == -1:
        return text, ""
    return text[:index], text[index + len("\n\n") :]


def render_stdout(payload: Any) -> str:
    """The decisions-summary.mjs CLI bytes for ``payload``."""
    section, findings = format_decisions(payload)
    if findings:
        return f"{section}\n\n{findings}\n"
    return f"{section}\n"


def format_decisions(payload: Any) -> tuple[str, str]:
    """Python port of ``formatDecisions``. Returns ``(section, findings)``."""
    if not _is_review(payload):
        return UNCHECKED, ""
    contradictions: list[dict[str, Any]] = []
    extrapolations: list[dict[str, Any]] = []
    approved: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    changes = payload.get("decision_changes") is True
    for item in payload["rows"]:
        row = item if isinstance(item, dict) else {}
        verdict = _one_line(row.get("verdict"))
        if verdict == "contradicted-without-approval":
            contradictions.append(row)
        elif verdict == "extrapolated-without-approval":
            extrapolations.append(row)
        elif changes and verdict == "changed-with-approval" and _keep_approved(row):
            approved.append(row)
        elif changes and verdict == "implicitly-superseded" and _decision_id(row) != "":
            history.append(row)
    lines = ["## Decisions", ""]
    if not contradictions and not extrapolations and not approved and not history:
        lines.append("No decision changes.")
    else:
        _append_group(lines, "contradicted-without-approval", contradictions, _contradiction_lines)
        _append_group(lines, "extrapolated-without-approval", extrapolations, _extrapolation_lines)
        _append_group(lines, "changed-with-approval", approved, _approved_lines)
        if history:
            lines.append("implicitly-superseded")
            lines.extend(_history_line(row) for row in history)
            lines.append("")
    section = re.sub(r"\n+$", "", "\n".join(lines))
    findings = "\n\n".join(
        [*_map(_finding_block, contradictions), *_map(_extrapolation_block, extrapolations)]
    )
    return section, findings


def _append_group(
    lines: list[str],
    heading: str,
    rows: list[dict[str, Any]],
    render: Any,
) -> None:
    if not rows:
        return
    lines.append(heading)
    for row in rows:
        lines.extend(render(row))
        lines.append("")


def _map(render: Any, rows: list[dict[str, Any]]) -> list[str]:
    return [render(row) for row in rows]


def _is_review(payload: Any) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("mode") == "review"
        and payload.get("registry") == "ok"
        and isinstance(payload.get("rows"), list)
    )


def _keep_approved(row: dict[str, Any]) -> bool:
    if _one_line(row.get("relation")) == "extrapolates":
        return _is_approved_extrapolation(row)
    return (
        _decision_id(row) != ""
        and row.get("approval") == "human"
        and _one_line(row.get("approver")) != ""
        and _link(row) != ""
    )


def _is_approved_extrapolation(row: dict[str, Any]) -> bool:
    return (
        _one_line(row.get("relation")) == "extrapolates"
        and row.get("approval") == "human"
        and _decision_id(row) != ""
        and _quote(row.get("human_clause")) != ""
        and _quote(row.get("pr_clause")) != ""
    )


def _contradiction_lines(row: dict[str, Any]) -> list[str]:
    return [
        f"- {_shown_id(row)}",
        f'- Human: "{_shown_quote(row.get("human_clause"))}"',
        f'- This PR: "{_shown_quote(row.get("pr_clause"))}"',
    ]


def _extrapolation_lines(row: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    decision = _decision_id(row)
    human = _quote(row.get("human_clause"))
    pair_incomplete = (decision == "") != (human == "")
    if decision != "" or pair_incomplete:
        lines.append(f"- {_MISSING if decision == '' else decision}")
    if human != "" or pair_incomplete:
        lines.append(f'- Human: "{_MISSING if human == "" else human}"')
    lines.append(f'- This PR: "{_shown_quote(row.get("pr_clause"))}"')
    return lines


def _approved_lines(row: dict[str, Any]) -> list[str]:
    if not _is_approved_extrapolation(row):
        return [f"- {_decision_id(row)} approved by {_one_line(row.get('approver'))}. {_link(row)}"]
    who = _one_line(row.get("approver"))
    url = _link(row)
    lead = f"- {_decision_id(row)} approved this extrapolation"
    if who != "":
        lead += f" by {who}"
    lead += "."
    if url != "":
        lead += f" {url}"
    return [
        lead,
        f'- Human: "{_quote(row.get("human_clause"))}"',
        f'- This PR: "{_quote(row.get("pr_clause"))}"',
    ]


def _history_line(row: dict[str, Any]) -> str:
    return f"- {_decision_id(row)}. History."


def _finding_block(row: dict[str, Any]) -> str:
    path, line = _anchor(row)
    lines = [
        _BADGE,
        f"{path}:{line}",
        "Contradicts a human decision",
        "",
        _relation_sentence(_one_line(row.get("relation"))),
        f'Human ({_shown_id(row)}): "{_shown_quote(row.get("human_clause"))}"',
        f'This PR: "{_shown_quote(row.get("pr_clause"))}"',
    ]
    if _contradiction_incomplete(row):
        lines.append(_INCOMPLETE)
    lines.append(
        "A person has to keep the human decision, supersede it, or defer. "
        "Merging does not resolve this."
    )
    return "\n".join(lines)


def _extrapolation_block(row: dict[str, Any]) -> str:
    path, line = _anchor(row)
    decision = _decision_id(row)
    human = _quote(row.get("human_clause"))
    pair_incomplete = (decision == "") != (human == "")
    lines = [
        _BADGE,
        f"{path}:{line}",
        "Extrapolates without a human approval",
        "",
        "This pull request extrapolates without a human approval.",
    ]
    if human != "" or pair_incomplete:
        clause = _MISSING if human == "" else human
        who = _MISSING if decision == "" else decision
        lines.append(f'Human ({who}): "{clause}"')
    lines.append(f'This PR: "{_shown_quote(row.get("pr_clause"))}"')
    if _extrapolation_incomplete(row):
        lines.append(_INCOMPLETE)
    lines.append("A later human decision has to approve this. Merging does not resolve this.")
    return "\n".join(lines)


def _relation_sentence(relation: str) -> str:
    if relation in {"narrows", "widens", "reverses"}:
        return f"This pull request {relation} a human decision without a human approval."
    return "This pull request contradicts a human decision without a human approval."


def _anchor(row: dict[str, Any]) -> tuple[str, int]:
    raw = _one_line(row.get("file_anchor"))
    if raw == "":
        return "pull_request", 1
    lined = _ANCHOR.fullmatch(raw)
    if lined and lined.group(1) != "" and int(lined.group(2)) > 0:
        return lined.group(1), int(lined.group(2))
    space = raw.find(" ")
    if space > 0:
        return raw[:space], 1
    return raw, 1


def _one_line(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return _NEWLINES.sub(" ", value).strip()


def _quote(value: Any) -> str:
    return _one_line(value)


def _shown_quote(value: Any) -> str:
    text = _quote(value)
    return _MISSING if text == "" else text


def _shown_id(row: dict[str, Any]) -> str:
    decision = _decision_id(row)
    return _MISSING if decision == "" else decision


def _contradiction_incomplete(row: dict[str, Any]) -> bool:
    return (
        _decision_id(row) == ""
        or _quote(row.get("human_clause")) == ""
        or _quote(row.get("pr_clause")) == ""
    )


def _extrapolation_incomplete(row: dict[str, Any]) -> bool:
    decision = _decision_id(row)
    human = _quote(row.get("human_clause"))
    if _quote(row.get("pr_clause")) == "":
        return True
    return (decision == "") != (human == "")


def _link(row: dict[str, Any]) -> str:
    return _one_line(row.get("source_url"))


def _decision_id(row: dict[str, Any]) -> str:
    return _one_line(row.get("decision_id"))


def _blocker_comments(findings: str, diff_text: str) -> list[ReviewComment]:
    from mira.core.engine import _diff_line_map

    if not findings.startswith(_BADGE):
        return []
    line_map = _diff_line_map(diff_text)
    comments: list[ReviewComment] = []
    for block in _finding_blocks(findings):
        located = _locate(block, line_map)
        if located is None:
            continue
        path, line, title = located
        comments.append(
            ReviewComment(
                path=path,
                line=line,
                end_line=None,
                severity=Severity.BLOCKER,
                category="other",
                title=title,
                body=block,
                confidence=0.99,
                source_pass="decisions",
            )
        )
    return comments


def _finding_blocks(findings: str) -> list[str]:
    parts = findings.split("\n\n" + _BADGE)
    return [parts[0], *(_BADGE + part for part in parts[1:])]


def _locate(block: str, line_map: dict[str, set[int]]) -> tuple[str, int, str] | None:
    lines = block.split("\n")
    if len(lines) < 3:
        return None
    path, line = _printed_anchor(lines[1])
    snapped = _snap(path, line, line_map)
    if snapped is None:
        return None
    return snapped[0], snapped[1], lines[2]


def _printed_anchor(text: str) -> tuple[str, int]:
    path, separator, number = text.rpartition(":")
    if separator == "" or path == "":
        return text, 1
    try:
        line = int(number)
    except ValueError:
        return text, 1
    if line <= 0:
        return text, 1
    return path, line


def _snap(path: str, line: int, line_map: dict[str, set[int]]) -> tuple[str, int] | None:
    covered = line_map.get(path) or set()
    if line in covered:
        return path, line
    if covered:
        return path, min(covered)
    for other, lines in line_map.items():
        if lines:
            return other, min(lines)
    return None
