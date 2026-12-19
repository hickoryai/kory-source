"""Decisions section for one frozen secondary review.

The seat reads the investigate skill's review mode and the review-pr
decisions reference from the pull request's base commit. This module prints
that answer in the Decisions section as short plain-language notes: one note
per behavior change, with person names, calendar dates and source links.
A change that contradicts an earlier decision with no approval also becomes
a required-decision finding: a Blocker a person must settle
(``mira.registry.required_decisions``). Other notes never block. It writes
no registry objects. A failure leaves the exact unchecked line and does not
raise.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import subprocess
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mira.models import ReviewComment, ReviewResult, Severity
from mira.registry import get_registry
from mira.registry.access import reviewer_context
from mira.registry.wording import NOBODY, present

logger = logging.getLogger(__name__)

UNCHECKED = "Decisions were not checked."
MAX_STEPS = 40

INVESTIGATE_PATH = ".claude/skills/investigate/SKILL.md"
DECISIONS_PATH = ".claude/skills/review-pr/references/decisions.md"
SCRIPT_PATH = ".claude/skills/review-pr/scripts/decisions-summary.mjs"

_BADGE = "🛑 Blocker — must fix before merge"
_FYI = "FYI — for the author"
_NEXT_H2 = re.compile(r"^## [^#]")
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
                "Every match is returned, so has_more is always false."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "concept": {"type": "string"},
                    "repo": {"type": "string"},
                    "path": {"type": "string"},
                    "symbol": {"type": "string"},
                    "status": {"type": "array", "items": {"type": "string"}},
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

_SOURCE_PROPERTIES: dict[str, Any] = {
    "person": {"type": "string"},
    "date": {"type": "string", "description": "Calendar date, YYYY-MM-DD."},
    "source": {"type": "string"},
    "quote": {"type": "string"},
    "url": {"type": "string"},
}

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
                "rows": {
                    "type": ["array", "null"],
                    "description": (
                        "One row per behavior change, not per line or per pasted clause. "
                        "A person reads each row as a plain-language note."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "verdict": {"type": "string"},
                            "decision_id": {"type": "string"},
                            "behavior": {
                                "type": "string",
                                "description": (
                                    "What the pull request changes, in plain words a person "
                                    "understands without knowing the review machinery. One or "
                                    "two sentences about behavior. Never paste rule, skill or "
                                    "code text. No registry ids and no verdict names."
                                ),
                            },
                            "requested": {
                                "type": "boolean",
                                "description": (
                                    "True when a person asked for this change: in a ticket, a "
                                    "session, the pull request, or a question pick."
                                ),
                            },
                            "earlier": {
                                "type": "object",
                                "description": (
                                    "The earlier decision this change departs from: the person's "
                                    "name, the date, where it was said (for example Linear, "
                                    "GitHub or a coding session), a short quote, and its link."
                                ),
                                "properties": _SOURCE_PROPERTIES,
                            },
                            "chosen_by": {
                                "type": "object",
                                "description": (
                                    "Who chose this pull request's version. kind is person or "
                                    "agent. For a person: name, date and link. For an agent: "
                                    "the model name when the pull request shows it."
                                ),
                                "properties": {
                                    "kind": {"type": "string", "enum": ["person", "agent"]},
                                    "person": {"type": "string"},
                                    "date": {"type": "string"},
                                    "url": {"type": "string"},
                                    "model": {"type": "string"},
                                },
                            },
                            "closest_request": {
                                "type": "object",
                                "description": (
                                    "For new behavior: the closest thing a person asked for, "
                                    "if any."
                                ),
                                "properties": _SOURCE_PROPERTIES,
                            },
                            "human_clause": {"type": "string"},
                            "source_url": {"type": "string"},
                            "file_anchor": {
                                "type": "string",
                                "description": "path:line of the change in this diff, if one.",
                            },
                            "confidence": {
                                "type": "number",
                                "minimum": 0.0,
                                "maximum": 1.0,
                                "description": (
                                    "How certain you are of this row's verdict, from 0 to 1. "
                                    "A contradicted row becomes a Blocker at this confidence."
                                ),
                            },
                        },
                    },
                },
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
    _add_sources(payload, registry)
    section, findings = _print(payload, script, node)
    if not section.startswith("## Decisions"):
        result.decisions_section = UNCHECKED
        return
    del findings
    comments = required_comments(payload)
    result.comments = [*result.comments, *comments]
    if comments:
        section += (
            "\n\nA change above departs from an earlier decision with no approval. "
            "It is posted as a Blocker that a person must settle."
        )
    result.decisions_section = section


_SOURCE_NAMES = {
    "linear": "Linear",
    "github": "GitHub",
    "git": "the repository history",
    "slack": "Slack",
    "session_history": "Kory Code",
}


_AGENT_AUTHOR = "the coding agent, not a person"


def _add_sources(payload: dict[str, Any], registry: Any) -> None:
    """Fill each row's earlier decision from its registry record.

    The record knows who said it, when, where, and the link, so it wins over
    what the seat wrote. The seat's quote is kept. A record that cannot be
    read leaves the row alone.
    """
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return
    access = reviewer_context()
    for row in rows:
        if not isinstance(row, dict):
            continue
        decision = _one_line(row.get("decision_id"))
        if decision == "":
            continue
        try:
            record = registry.get_visible(decision, access)
        except Exception:
            continue
        if not isinstance(record, dict):
            continue
        given = row.get("earlier")
        earlier = dict(given) if isinstance(given, dict) else {}
        found = _record_source(record)
        for key, value in found.items():
            if value:
                earlier[key] = value
        row["earlier"] = earlier


def _record_source(record: dict[str, Any]) -> dict[str, Any]:
    def text(key: str) -> str:
        value = record.get(key)
        return value if isinstance(value, str) else ""

    def moment(key: str) -> float:
        value = record.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            return 0
        return value

    kind = record.get("author_kind")
    person = text("author") if kind == "human" else ""
    if kind == "agent":
        # An agent made it. A person's name the seat guessed must not print.
        person = _AGENT_AUTHOR
    return {
        "person": person,
        "date": moment("source_created_at") or moment("created_at"),
        "source": _SOURCE_NAMES.get(text("source_system"), ""),
        "url": text("source_url"),
    }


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
                return json.dumps(await self._explain(args), default=str)
            return await asyncio.to_thread(self._execute_sync, name, args)
        except Exception as exc:
            return json.dumps({"error": type(exc).__name__})

    def _execute_sync(self, name: str, args: dict[str, Any]) -> str:
        if name == "search_decisions":
            payload: Any = self._search(args)
        elif name == "get_decision_chain":
            payload = self._chain(args)
        elif name == "get_context":
            payload = self._context(args)
        else:
            payload = {"error": "UnknownTool"}
        # The seat's answer is posted on the PR: it reads only what anyone may.
        shown = present(self.registry.db, json.loads(json.dumps(payload, default=str)))
        return json.dumps(shown, default=str)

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
        return await QuestionService(
            self.registry, present_answer=lambda reader, payload: present(reader.db, payload)
        ).explain_pr_decisions(
            str(repo),
            int(number),
            self.access,
            expected_head_sha=expected,
        )

    def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        items, has_more = self.registry.search_page(
            str(args.get("query") or ""),
            concept=args.get("concept") or None,
            repo=args.get("repo") or None,
            path=args.get("path") or None,
            symbol=args.get("symbol") or None,
            # A human statement counts whatever its record's status.
            statuses=None,
            access=self.access,
            match="any",
            viewer=NOBODY,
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
            platform="github",
            symbols=args.get("symbols") or [],
            concepts=args.get("concepts") or [],
            access=self.access,
            include_agent_records=True,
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
    """Split printer stdout into the section and any trailing finding text.

    The current printer returns no findings. An older base script may still
    print an FYI line or the blocker badge. The split keeps that text out of
    the section. Callers do not post it as a review comment.
    """
    text = stdout[:-1] if stdout.endswith("\n") else stdout
    index = -1
    for marker in (_FYI, _BADGE):
        found = text.find("\n\n" + marker)
        if found != -1 and (index == -1 or found < index):
            index = found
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
    """Python port of ``formatDecisions``. Returns ``(section, findings)``.

    Each behavior change prints as one plain-language note. A conflict with an
    earlier decision prints the decision note. A change nobody asked for prints
    the new-behavior note. A change a person asked for prints nothing. Notes
    never block and never name registry ids or verdicts.
    """
    if not _is_review(payload):
        return UNCHECKED, ""
    conflicts: list[dict[str, Any]] = []
    additions: list[dict[str, Any]] = []
    for item in payload["rows"]:
        row = item if isinstance(item, dict) else {}
        verdict = _one_line(row.get("verdict"))
        if verdict in _CONFLICT_VERDICTS:
            _merge_conflict(conflicts, row)
        elif verdict in _NEW_BEHAVIOR_VERDICTS and _is_new_behavior(row):
            _merge_addition(additions, row)
    taken = {note["key"] for note in conflicts}
    additions = [note for note in additions if note["key"] not in taken]
    notes = [_conflict_note(note) for note in conflicts]
    notes.extend(_addition_note(note) for note in additions)
    lines = ["## Decisions", ""]
    if not notes:
        lines.append("No decision changes.")
    else:
        lines.append("\n\n".join(notes))
    return "\n".join(lines), ""


_CONFLICT_VERDICTS = frozenset({"contradicted-without-approval"})
_NEW_BEHAVIOR_VERDICTS = frozenset({"extrapolates", "extrapolated-without-approval"})
_VERDICT_WORDS = re.compile(
    r"\b(?:contradicted-without-approval|extrapolated-without-approval|"
    r"changed-with-approval|implicitly-superseded)\b"
)
_REGISTRY_ID = re.compile(r"\b(?:reg|dec|cpt|evd|doc)_[A-Za-z0-9_]+")
_SPACES = re.compile(r"[ \t]{2,}")
_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:$|[T ])")
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_HARD_BREAK = "  \n"
_NOT_DESCRIBED = "The review did not describe this change in plain words."
_NO_FACTS = "someone (name not recorded)"


def _is_new_behavior(row: dict[str, Any]) -> bool:
    """A person asked for it, or said yes to it: that is not new behavior."""
    return row.get("requested") is not True and row.get("approval") != "human"


def _merge_conflict(notes: list[dict[str, Any]], row: dict[str, Any]) -> None:
    behavior = _behavior(row)
    source = _earlier(row)
    earlier = _source_text(source, with_in=True)
    key = _behavior_key(behavior) if behavior else "\0" + earlier
    for note in notes:
        if note["key"] == key:
            # A row with no facts adds nothing to a note that already has a
            # line; a row with facts replaces the no-facts placeholder.
            if _has_facts(source) and earlier not in note["earlier"]:
                note["earlier"] = [item for item in note["earlier"] if item != _NO_FACTS]
                note["earlier"].append(earlier)
            if note["chooser"] == "":
                note["chooser"] = _conflict_chooser(row)
            return
    notes.append(
        {
            "key": key,
            "behavior": behavior,
            "earlier": [earlier],
            "chooser": _conflict_chooser(row),
        }
    )


def _merge_addition(notes: list[dict[str, Any]], row: dict[str, Any]) -> None:
    behavior = _behavior(row)
    closest = _closest(row)
    key = _behavior_key(behavior) if behavior else "\1" + _addition_chooser(row) + "\1" + closest
    for note in notes:
        if note["key"] == key:
            if closest and closest not in note["closest"]:
                note["closest"].append(closest)
            if note["chooser"] == "":
                note["chooser"] = _addition_chooser(row)
            return
    notes.append(
        {
            "key": key,
            "behavior": behavior,
            "chooser": _addition_chooser(row),
            "closest": [closest] if closest else [],
        }
    )


def _conflict_note(note: dict[str, Any]) -> str:
    lines = [
        "\u2139\ufe0f Decision note (for information, does not block)",
        f"What this PR changes: {note['behavior'] or _NOT_DESCRIBED}",
    ]
    lines.extend(f"Earlier decision: {text}" for text in note["earlier"])
    lines.append(f"Who chose this PR's version: {note['chooser'] or 'not recorded'}")
    return _HARD_BREAK.join(lines)


def _addition_note(note: dict[str, Any]) -> str:
    lines = [
        "\u2139\ufe0f New behavior nobody asked for (does not block)",
        f"What this PR adds: {note['behavior'] or _NOT_DESCRIBED}",
        f"Chosen by: {note['chooser'] or 'not recorded'}",
    ]
    lines.extend(f"Closest thing a person asked for: {text}" for text in note["closest"])
    return _HARD_BREAK.join(lines)


def _behavior(row: dict[str, Any]) -> str:
    return _clean(row.get("behavior"))


def _behavior_key(behavior: str) -> str:
    return " ".join(behavior.lower().split())


def _field(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _earlier(row: dict[str, Any]) -> dict[str, Any]:
    earlier = dict(_field(row.get("earlier")))
    if _clean(earlier.get("quote")) == "":
        earlier["quote"] = row.get("human_clause")
    if _url(earlier.get("url")) == "":
        earlier["url"] = row.get("source_url")
    return earlier


def _closest(row: dict[str, Any]) -> str:
    closest = _field(row.get("closest_request"))
    if not _has_facts(closest):
        return ""
    return _source_text(closest, with_in=False)


def _has_facts(source: dict[str, Any]) -> bool:
    """True when a person, date, source, quote or link is recorded."""
    return bool(
        _clean(source.get("person"))
        or _date(source.get("date"))
        or _clean(source.get("source"))
        or _clean(source.get("quote"))
        or _url(source.get("url"))
    )


def _source_text(source: dict[str, Any], *, with_in: bool) -> str:
    """``Person, date, in Source: "quote" (link)``. Missing parts are left out."""
    person = _clean(source.get("person")) or _NO_FACTS
    parts = [person]
    date = _date(source.get("date"))
    if date:
        parts.append(date)
    where = _clean(source.get("source"))
    if where:
        parts.append(f"in {where}" if with_in else where)
    text = ", ".join(parts)
    quote = _clean(source.get("quote"))
    if quote:
        text += f': "{quote}"'
    url = _url(source.get("url"))
    if url:
        text += f" ({url})"
    return text


def _chooser(row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    chosen = _field(row.get("chosen_by"))
    kind = _one_line(chosen.get("kind"))
    if kind not in {"person", "agent"}:
        legacy = _one_line(row.get("author_kind"))
        kind = {"human": "person", "agent": "agent"}.get(legacy, "")
    return kind, chosen


def _agent_label(chosen: dict[str, Any]) -> str:
    model = _clean(chosen.get("model"))
    return f"the coding agent ({model})" if model else "the coding agent"


def _person_label(chosen: dict[str, Any]) -> str:
    person = _clean(chosen.get("person")) or "a person (name not recorded)"
    date = _date(chosen.get("date"))
    text = f"{person}, {date}" if date else person
    url = _url(chosen.get("url"))
    if url:
        text += f" ({url})"
    return text


def _conflict_chooser(row: dict[str, Any]) -> str:
    kind, chosen = _chooser(row)
    if kind == "agent":
        return f"{_agent_label(chosen)}, not a person"
    if kind == "person":
        return _person_label(chosen)
    return ""


def _addition_chooser(row: dict[str, Any]) -> str:
    kind, chosen = _chooser(row)
    if kind == "agent":
        return _agent_label(chosen)
    if kind == "person":
        return _person_label(chosen)
    return ""


def _date(value: Any) -> str:
    """A calendar date such as ``December 8, 2026``. Other text is kept as written."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int | float):
        if value <= 0:
            return ""
        try:
            moment = datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return ""
        return f"{_MONTHS[moment.month - 1]} {moment.day}, {moment.year}"
    text = _clean(value)
    match = _ISO_DATE.match(text)
    if match is None:
        return text
    year, month, day = (int(group) for group in match.groups())
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        return text
    return f"{_MONTHS[month - 1]} {day}, {year}"


def _url(value: Any) -> str:
    """A source link. A link that carries a registry id is not shown."""
    url = _one_line(value)
    if url == "" or " " in url or _REGISTRY_ID.search(url):
        return ""
    return url


def _clean(value: Any) -> str:
    """One line with no registry ids and no internal verdict names."""
    text = _one_line(value)
    if text == "":
        return ""
    text = _VERDICT_WORDS.sub("", _REGISTRY_ID.sub("", text))
    return _SPACES.sub(" ", text).strip()


def _is_review(payload: Any) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("mode") == "review"
        and payload.get("registry") == "ok"
        and isinstance(payload.get("rows"), list)
    )


def _one_line(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return _NEWLINES.sub(" ", value).strip()


_FILE_ANCHOR = re.compile(r"^(?P<path>[^\s:]+):(?P<line>\d+)(?:-\d+)?$")


def _anchor_of(row: dict[str, Any]) -> tuple[str, int]:
    """The row's ``file_anchor`` as ``(path, line)``; ``("", 1)`` when it has none."""
    match = _FILE_ANCHOR.match(_one_line(row.get("file_anchor")))
    if match is None:
        return "", 1
    return match.group("path"), max(1, int(match.group("line")))


def required_comments(payload: Any) -> list[ReviewComment]:
    """One required-decision Blocker per change that contradicts an earlier decision.

    Printer text (an older base script's FYI line or badge) is never posted.
    The finding is built from the rows: what changes, the earlier decision and
    who chose this version. ``finish_review`` anchors it on a diff line.
    """
    if not _is_review(payload):
        return []
    comments: list[ReviewComment] = []
    seen: set[str] = set()
    for item in payload["rows"]:
        row = item if isinstance(item, dict) else {}
        if _one_line(row.get("verdict")) not in _CONFLICT_VERDICTS:
            continue
        if row.get("approval") == "human":
            continue
        behavior = _behavior(row)
        earlier = _source_text(_earlier(row), with_in=True)
        key = _behavior_key(behavior) if behavior else "\0" + earlier
        if key in seen:
            continue
        seen.add(key)
        chooser = _conflict_chooser(row) or "not recorded"
        path, line = _anchor_of(row)
        confidence = row.get("confidence")
        comments.append(
            ReviewComment(
                path=path,
                line=line,
                end_line=None,
                severity=Severity.BLOCKER,
                category="other",
                title="This change departs from an earlier decision",
                body="\n".join(
                    [
                        f"What this PR changes: {behavior or _NOT_DESCRIBED}",
                        f"Earlier decision: {earlier}",
                        f"Who chose this PR's version: {chooser}",
                        "",
                        "Follow the earlier decision, or have a person decide to change it.",
                    ]
                ),
                # The reviewer's own confidence. None given is 0, shown as
                # "not given"; a value is never made up.
                confidence=(
                    float(confidence)
                    if isinstance(confidence, int | float)
                    and not isinstance(confidence, bool)
                    and 0 <= confidence <= 1
                    else 0.0
                ),
                source_pass="decisions",
                decision_required=True,
                decision_id=_one_line(row.get("decision_id")),
            )
        )
    return comments
