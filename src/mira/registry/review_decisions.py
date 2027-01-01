"""Decisions section for one frozen secondary review.

The seat uses the installed review instructions with optional repository
context from the pull request's base commit. This module prints
the answer in the Decisions section as short plain-language notes: one note
per behavior change, with person names, calendar dates and source links.
A change that breaks a protected rule (production data approval, access control,
secrets) or does what a person explicitly prohibited also becomes a
required-decision finding: a Blocker that stays until the change is removed or a
person's decision covers it (``mira.registry.required_decisions``). Every other
note, new behavior included, is information and blocks nothing. While the decision
checks are on (``mira.decision_checks``), every change that contradicts an
earlier decision, and each major change nobody asked for, becomes such a finding. It writes
no registry objects.

The pass never holds a review back. It has a time limit, retries included, and
a limit on the text it sends. When it cannot finish, for any reason, the review
posts with its real score and the exact unchecked line. A conflict the pass had
already proved still posts as a Blocker.

Before it judges, the seat is given what people already said yes to for this pull request
(``mira.registry.review_confirmations``) and the findings of earlier versions whose lines did
not change (``mira.registry.decision_carry``).

The pass is complete only when the seat was sent every live person's record that
touches the change, shares one of its concepts, or applies company-wide.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import re
import shutil
import subprocess
import tempfile
import time
from calendar import monthrange
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

from mira import decision_checks
from mira.exceptions import SendBudgetExceeded
from mira.llm.kory import SendBudget, caller_closes_cancelled_turn, send_budget
from mira.models import (
    DecisionReviewReceipt,
    DecisionSettlement,
    ReviewComment,
    ReviewResult,
    Severity,
)
from mira.registry import (
    compact_results,
    decision_carry,
    get_registry,
    mcp_limits,
    review_confirmations,
    screening,
)
from mira.registry.access import AccessDenied, reviewer_context
from mira.registry.guidance import PACKAGE_REVISION, review_instructions
from mira.registry.model import NotFound, RegistryError
from mira.registry.search_cursor import decode_cursor, encode_cursor
from mira.registry.service import is_person_record
from mira.registry.wording import NOBODY, present
from mira.tracing.review_usage import note_lookup

logger = logging.getLogger(__name__)

UNCHECKED = "Decisions were not checked."
MAX_STEPS = 40
# Unusable replies asked again in one pass. Each one also uses a step.
MAX_REASKS = 2
# Kept free in each request for the tool list, the output rules and short errors.
_TURN_HEADROOM_BYTES = 256 * 1024
_SEARCH_PAGE_SIZE = 20
_CONTEXT_PAGE_SIZE = 20

# An operator can change both limits without a release.
SECONDS_ENV = "KORY_SOURCE_DECISION_CHECK_SECONDS"
EXTRA_BYTES_ENV = "KORY_SOURCE_DECISION_CHECK_EXTRA_BYTES"
DEFAULT_SECONDS = 600
# Allowed on top of twice the first prompt.
DEFAULT_EXTRA_BYTES = 400_000
# How often a gate review runs an unfinished check, inside the one time limit.
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 15.0
# Above the measured p99 of late turns in completed production checks (164 s).
# Two full turn attempts leave two minutes of the default check allowance.
MODEL_TURN_SECONDS = 240.0
# Kept back from the time limit to close the model session.
_CLOSE_SECONDS = 10.0
# Kept free in the text limit for the tool list and output rules of a last step.
_STEP_OVERHEAD_BYTES = 40_000
# Trying again cannot help: the input is missing or a limit is used up.
_FINAL_REASONS = frozenset(
    {
        "no_snapshot",
        "invalid_package",
        "no_registry",
        "no_seat",
        "over_budget",
        "step_cap",
        "timed_out",
    }
)

INVESTIGATE_PATH = ".claude/skills/investigate/SKILL.md"
DECISIONS_PATH = ".claude/skills/review-pr/references/decisions.md"

_BADGE = "🛑 Blocker — must fix before merge"
_FYI = "FYI — for the author"
_NEXT_H2 = re.compile(r"^## [^#]")
_NEWLINES = re.compile(r"[\r\n]+")
_SECTION_START = "## Decisions\n\n"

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
                "Live claims that apply to this change, as pages of 20 short rows. Pass "
                "repo, paths, symbols and concepts, and the same values for every page. "
                "Records linked to the files and symbols come first, then concept "
                "matches, then company-wide records. In each group people's records come "
                "first. The check is complete only after you have been sent every "
                "person's record, so read all pages with made_by set to person: "
                "people_left counts what is still missing. Several pages can go in one "
                "list of lookups. Agents' records stay available with made_by set to "
                "agent and through search_decisions. Use get_decision_chain with a row's "
                "id to read the full record."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "paths": {"type": "array", "items": {"type": "string"}},
                    "symbols": {"type": "array", "items": {"type": "string"}},
                    "concepts": {"type": "array", "items": {"type": "string"}},
                    "made_by": {"type": "string", "enum": ["person", "agent"]},
                    "page": {"type": "integer", "description": "From 1."},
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
                "confidence. Returns up to 20 short rows. When has_more is true, pass "
                "next_cursor as cursor with the same search filters to see the next page. "
                "If results change, restart without a cursor. Use get_decision_chain "
                "with a result's id to read the full record."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "concept": {"type": "string"},
                    "repo": {"type": "string"},
                    "path": {"type": "string"},
                    "symbol": {"type": "string"},
                    "cursor": {"type": "string"},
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
                "Full records in the supersession chain through an id, oldest first, "
                "including retired records."
            ),
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
            },
        },
    },
)


class _Unchecked(Exception):
    """A decision pass that could not complete."""


class _ModelTurnTimedOut(_Unchecked):
    """A model turn used its own time allowance."""


def _load_package() -> tuple[str, dict[str, Any], str]:
    root = files("mira.registry").joinpath("decision_review", PACKAGE_REVISION)
    instructions = review_instructions()
    submit = _load_submit_tool()
    script = root.joinpath("decisions-summary.mjs").read_text(encoding="utf-8")
    schema = submit["function"]["parameters"]
    if (
        not instructions.strip()
        or not script.strip()
        or submit["function"]["name"] != "submit_decisions"
        or not schema["properties"]["rows"]["items"]["properties"]["verdict"]["enum"]
    ):
        raise ValueError("Incomplete decision review package")
    return instructions, submit, script


def _load_submit_tool() -> dict[str, Any]:
    root = files("mira.registry").joinpath("decision_review", PACKAGE_REVISION)
    return json.loads(root.joinpath("submit-decisions.json").read_text(encoding="utf-8"))


def citation_tools() -> list[dict[str, Any]]:
    """The citation judge submits a judgment for one finding, without a review envelope."""
    submit = _load_submit_tool()
    envelope = submit["function"]["parameters"]
    envelope["required"] = ["head", "rows"]
    row = envelope["properties"]["rows"]["items"]
    row["required"] = [*row["required"], "open_part"]
    row["properties"]["open_part"] = {
        "type": "string",
        "description": (
            "What a person must still decide, in one plain sentence, when the cited decision "
            "does not settle the whole finding. Empty when it does."
        ),
    }
    return [*_READ_TOOLS, submit]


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
        decision_review=None,
        decision_settlements=[],
    )


def add_decision_pass(result: ReviewResult, decided: ReviewResult) -> None:
    """Add to a review what this pass attached to its own ``decided`` result."""
    result.comments = [*result.comments, *decided.comments]
    result.decisions_section = decided.decisions_section
    result.decision_review = decided.decision_review
    result.decision_settlements = decided.decision_settlements


async def attach_review_decisions(
    engine: Any,
    reader: Any,
    snapshot: Any,
    diff_text: str,
    result: ReviewResult,
    *,
    required: bool = True,
    recorded: Callable[[], tuple[list[Any], str]] | None = None,
) -> None:
    """Attach the pass, or say plainly that decisions were not checked.

    It always returns inside the time limit and never withholds the review. A
    ``required`` pass that fails is tried again while time and text remain.
    ``recorded`` reads the pull request's recorded findings and its last reviewed head.
    """
    result.decisions_section = UNCHECKED
    head = getattr(getattr(snapshot, "meta", None), "head_sha", "")
    seconds = mcp_limits.positive_int(SECONDS_ENV, DEFAULT_SECONDS)
    started = time.monotonic()
    deadline = started + seconds
    run = _Run(
        SendBudget(mcp_limits.positive_int(EXTRA_BYTES_ENV, DEFAULT_EXTRA_BYTES)),
        close_seconds=min(_CLOSE_SECONDS, seconds / 10),
        recorded=recorded,
    )
    reason = ""
    limited = send_budget.set(run.budget)
    tracking = _active_run.set(run)
    try:
        for attempt in range(1, (MAX_ATTEMPTS if required else 1) + 1):
            reason = await _attempt(
                _attach(engine, reader, snapshot, diff_text, result, run),
                deadline - run.close_seconds - time.monotonic(),
                run.close_seconds,
            )
            if not reason or reason in _FINAL_REASONS:
                break
            left = deadline - run.close_seconds - time.monotonic()
            if attempt == MAX_ATTEMPTS or left <= RETRY_DELAY_SECONDS:
                break
            logger.info("decision pass attempt=%d reason=%s; trying again", attempt, reason)
            await asyncio.sleep(RETRY_DELAY_SECONDS)
    finally:
        _active_run.reset(tracking)
        send_budget.reset(limited)
    if reason:
        proved, carried = _carried(run.carry, run.proved)
        result.comments = [*result.comments, *proved, *carried]
        notes = [_PROVED_NOTE_ON if decision_checks.on() else _PROVED_NOTE] if proved else []
        notes += [_CARRIED_OPEN] if carried else []
        result.decisions_section = " ".join([UNCHECKED, *notes])
    outcome: Literal["checked", "unchecked"] = "unchecked" if reason else "checked"
    result.decision_review = DecisionReviewReceipt(PACKAGE_REVISION, head, outcome, reason)
    logger.info(
        "decision pass package=%s head=%s outcome=%s reason=%s sent_bytes=%d limit_bytes=%d "
        "seconds=%.3f model_turns=%d model_turn_timeouts=%d",
        PACKAGE_REVISION,
        head,
        outcome,
        reason,
        run.budget.sent,
        run.budget.limit,
        time.monotonic() - started,
        run.model_turns,
        run.model_turn_timeouts,
    )


async def _attempt(work: Coroutine[Any, Any, None], seconds: float, close_seconds: float) -> str:
    """Run one attempt. "" when it finished, else why it did not.

    It has its own task, because a cancelled attempt can still wait for its model
    session to close. The review goes on after ``close_seconds`` of that.
    """
    task = asyncio.create_task(work)
    try:
        await asyncio.wait({task}, timeout=max(0.0, seconds))
        if task.done():
            await task
            return ""
        return "timed_out"
    except _Unchecked as exc:
        return str(exc)
    except Exception:
        logger.warning("decision pass failed", exc_info=True)
        return "internal_error"
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=close_seconds)


_PROVED_NOTE = (
    "The check stopped early. A change it had already found to break a protected or "
    "prohibited rule is posted as a Blocker that a person must settle."
)
_PROVED_NOTE_ON = (
    "The check stopped early. A change it had already found to depart from an earlier "
    "decision or add a major change nobody asked for is posted as a Blocker."
)


_CARRIED_OPEN = (
    "A decision finding from an earlier version stays open, because its lines did not change."
)


@dataclass
class _Run:
    """What the attempts of one pass share."""

    budget: SendBudget
    close_seconds: float
    # Blockers of the last valid answer, kept when the pass then cannot finish.
    proved: list[ReviewComment] = field(default_factory=list)
    recorded: Callable[[], tuple[list[Any], str]] | None = None
    # The findings of earlier versions that hold on this one, once they are read.
    carry: decision_carry.Carry | None = None
    model_turns: int = 0
    model_turn_timeouts: int = 0


_active_run: ContextVar[_Run | None] = ContextVar("decision_review_run", default=None)


async def _attach(
    engine: Any,
    reader: Any,
    snapshot: Any,
    diff_text: str,
    result: ReviewResult,
    run: _Run,
) -> None:
    if snapshot is None or getattr(snapshot, "meta", None) is None:
        raise _Unchecked("no_snapshot")
    meta = snapshot.meta
    if not meta.head_sha or not meta.base_sha:
        raise _Unchecked("no_snapshot")
    try:
        rows, last_head = await asyncio.to_thread(run.recorded) if run.recorded else ([], "")
        carry = decision_carry.load(rows, last_head, diff_text or "", current_head=meta.head_sha)
    except Exception as exc:
        raise _Unchecked("registry_read_failed") from exc
    run.carry = carry
    try:
        instructions, submit, script = _load_package()
    except Exception as exc:
        raise _Unchecked("invalid_package") from exc
    registry = get_registry(create=False)
    if registry is None:
        raise _Unchecked("no_registry")
    try:
        carry.settled = await asyncio.to_thread(
            lambda: [
                item for item in carry.settled if _is_live_word(registry, meta, item.settled_by)
            ]
        )
        settled_keys = {item.key for item in carry.settled}
        carry.open = [item for item in carry.open if item.key not in settled_keys]
    except Exception as exc:
        raise _Unchecked("registry_read_failed") from exc
    llm = getattr(engine, "llm", None)
    if llm is None or not hasattr(llm, "complete_agentic"):
        raise _Unchecked("no_seat")
    context = await _repository_context(reader, meta.base_sha)
    try:
        accepted = {row.decision_id for row in rows if row.decision_id}
        confirmations, more = await asyncio.to_thread(
            review_confirmations.for_pull_request, registry, meta, accepted
        )
    except Exception as exc:
        raise _Unchecked("registry_read_failed") from exc
    known: dict[str, Any] = {"confirmations": confirmations, "earlier_findings": carry.prompt()}
    if more:
        known["more_confirmations"] = more
    messages = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": _prompt(context, snapshot, diff_text or "", known)},
    ]
    reads = _DecisionReads(
        registry,
        snapshot,
        frozen_base=meta.base_sha,
        changed_paths=tuple(snapshot.changed_paths),
        list_people=True,
    )

    async def submitted(payload: dict[str, Any]) -> None:
        """Keep the conflicts of a well-formed answer, whatever happens to the pass after it."""
        _check_submission(payload, reads, submit)
        for row in payload["rows"]:
            row.pop("passed", None)  # Only ``_apply_owner`` sets it.
        _keep_settled(payload, carry)
        if reads.context_read:
            # The pass can end during the lookup. An answer nobody could read settles nothing.
            run.proved = required_comments(payload, finished=False, diff=carry.diff)
        try:
            await asyncio.to_thread(_apply_owner, payload, registry, meta)
        except Exception:
            # What is prohibited then stays a Blocker.
            logger.warning("the owner's answers could not be read", exc_info=True)
        if reads.context_read:
            run.proved = required_comments(payload, finished=False, diff=carry.diff)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(_add_sources, payload, registry)
                run.proved = required_comments(payload, finished=False, diff=carry.diff)
        # Last: a conflict that an answer names stays, also when the answer disagrees with itself.
        _check_verdicts(payload)

    try:
        payload = await _ask(
            llm,
            messages,
            [*_READ_TOOLS, submit],
            reads,
            submitted=submitted,
            close_seconds=run.close_seconds,
        )
    except _Unchecked:
        raise
    except SendBudgetExceeded as exc:
        logger.warning("decision pass stopped: %s", exc)
        raise _Unchecked("over_budget") from exc
    except Exception as exc:
        raise _Unchecked("model_failure") from exc
    _check_evidence(reads)
    try:
        await asyncio.to_thread(_add_sources, payload, registry)
    except Exception as exc:
        raise _Unchecked("registry_read_failed") from exc
    try:
        node = shutil.which("node")
        section = await asyncio.to_thread(_print, payload, script, node)
    except Exception as exc:
        raise _Unchecked("renderer_failed") from exc
    if not section.startswith(_SECTION_START) or not section[len(_SECTION_START) :].strip():
        raise _Unchecked("invalid_renderer_output")
    findings = required_comments(payload, diff=carry.diff)
    run.proved = findings
    checks_on = decision_checks.on()
    settlements = (
        await _approved(payload, carry, findings, llm, registry, reader, meta) if checks_on else []
    )
    comments, carried = (
        carry.apply(findings, approved=(item.key for item in settlements))
        if checks_on
        else (findings, [])
    )
    result.decision_settlements = settlements
    if carried:
        section = _with_carried(section, carried)
        comments = [*comments, *carried]
    result.comments = [*result.comments, *comments]
    if comments:
        why = (
            "No person approved a change above."
            if decision_checks.on()
            else "A change above breaks a rule that stays enforced."
        )
        section += f"\n\n{why} It is posted as a Blocker that a person must settle."
    result.decisions_section = section


def _is_live_word(registry: Any, meta: Any, decision_id: str) -> bool:
    """Whether the id is a live decision of a person that this review may read."""
    if not decision_id:
        return False
    row = registry._get_many([decision_id]).get(decision_id)
    return (
        row is not None
        and row["kind"] == "decision"
        and review_confirmations.readable(row)
        and review_confirmations.bound_to_pull(row, meta.url)
    )


def _keep_settled(payload: dict[str, Any], carry: decision_carry.Carry) -> None:
    """Reuse approval only for a verified repeat of the same finding."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in payload["rows"]:
        claim = _one_line(row.get("repeats"))
        if claim and row["verdict"] in _UNAPPROVED_VERDICTS and row.get("approval") != "human":
            groups.setdefault(claim, []).append(row)
    for claim, rows in groups.items():
        conflicts, additions = _notes(rows)
        notes = conflicts + additions
        if len(notes) != 1:
            continue
        note = notes[0]
        conflict = note in conflicts
        basis = _basis(note, carry.diff, conflict=conflict)
        place = decision_carry.basis_place(basis)
        if not basis or any(
            _evidence_anchor(row, carry.diff) != (place, basis["clause"])
            or _behavior_key(_behavior(row)) != basis.get("behavior")
            or (row["verdict"] in _CONFLICT_VERDICTS) != conflict
            or (not conflict and _one_line(row.get("major_change")) != basis.get("kind"))
            for row in rows
        ):
            continue
        decisions = frozenset(basis.get("decisions", []))
        if conflict and decisions != {_one_line(row.get("decision_id")) for row in rows}:
            continue
        subject = decision_carry.Subject(
            conflict, basis.get("kind", ""), decisions, place, basis["clause"], basis["behavior"]
        )
        if (settled := carry.settled_as(claim, subject)) is not None:
            for row in rows:
                row.update(
                    verdict="changed-with-approval",
                    approval="human",
                    decision_id=settled.settled_by,
                )


async def _approved(
    payload: dict[str, Any],
    carry: decision_carry.Carry,
    findings: list[ReviewComment],
    llm: Any,
    registry: Any,
    reader: Any,
    meta: Any,
) -> list[DecisionSettlement]:
    """Verify a proposed settlement with the same rules as a posted finding citation."""
    from mira.registry.required_decisions import comment_json, judge_citation

    open_by_key = {item.key: item for item in carry.open}
    answers = payload.get("earlier_findings")
    if not isinstance(answers, list):
        return []
    settlements = {}
    seen = set()
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        key = _one_line(answer.get("id"))
        if key in seen:
            settlements.pop(key, None)
            continue
        seen.add(key)
        item = open_by_key.get(key)
        why = _one_line(answer.get("why"))
        decision = _one_line(answer.get("decision_id"))
        if item is None or not item.subject.clause or answer.get("state") != "approved" or not why:
            continue
        if any(
            item.subject.agrees(
                decision_carry.subject_of(
                    comment, decision_carry.basis_place(comment.decision_basis)
                ),
            )
            for comment in findings
        ):
            continue
        try:
            if not await asyncio.to_thread(_is_live_word, registry, meta, decision):
                continue
        except Exception:
            logger.warning("could not read a proposed approval", exc_info=True)
            continue
        refusal = await judge_citation(
            llm,
            registry,
            reader,
            repo=f"{meta.owner}/{meta.repo}",
            pr_number=meta.number,
            base=meta.base_sha,
            head=meta.head_sha,
            finding={
                "title": item.comment.title,
                "body": item.comment.body,
                "earlier_decision_ids": sorted(item.subject.decisions),
                "pr_clause": item.subject.clause,
            },
            decision_id=decision,
            reason=why,
        )
        if not refusal:
            settlements[key] = DecisionSettlement(
                key, item.head, decision, why, comment_json(item.comment)
            )
    return list(settlements.values())


def _carried(
    carry: decision_carry.Carry | None, comments: list[ReviewComment]
) -> tuple[list[ReviewComment], list[ReviewComment]]:
    """This review's findings under their earlier ids, and the open ones it did not repeat.

    With the checks off, only the changes that this review finds can block.
    """
    if carry is None or not decision_checks.on():
        return comments, []
    return carry.apply(comments)


def _with_carried(section: str, carried: list[ReviewComment]) -> str:
    notes = []
    for comment in carried:
        facts = comment.body.rpartition("\n\n")[0].split("\n")
        title = f"\u2139\ufe0f {comment.title} ({_BLOCKS})"
        notes.append(_HARD_BREAK.join([title, *(line for line in facts if line)]))
    body = section[len(_SECTION_START) :].strip()
    kept = [] if body == "No decision changes." else [body]
    return _SECTION_START + "\n\n".join([*kept, *notes])


def _apply_owner(payload: dict[str, Any], registry: Any, meta: Any) -> None:
    """Let through each conflict that the pull request's author already accepted in the same words.

    That never covers a protected rule.
    """
    db = registry.db
    person: str | None = None
    for row in payload["rows"]:
        if row["verdict"] not in _CONFLICT_VERDICTS or not _stops(row):
            continue
        if person is None:
            person = _person_of_login(db, str(getattr(meta, "author", "") or ""))
        if not person:
            return
        answer = screening.answered(
            db, _one_line(row.get("decision_id")), _one_line(row.get("pr_clause")), person
        )
        if answer == "supersede" and not _stops({**row, "passed": True}):
            row["passed"] = True


def _person_of_login(db: Any, login: str) -> str:
    """The dashboard account of a pull request's author, or ''."""
    if not login:
        return ""
    rows = db.execute(
        "SELECT person FROM registry_github_logins WHERE LOWER(github_login) = ?", (login.lower(),)
    )
    return rows[0][0] if len(rows) == 1 else ""


def _check_submission(
    payload: dict[str, Any], reads: _DecisionReads, submit: dict[str, Any]
) -> None:
    """Refuse an answer that is malformed or is not about this frozen change."""
    if payload.get("head") != reads.head:
        raise _Unchecked("wrong_head")
    if payload.get("base") != reads.base or payload.get("repo") != reads.repo:
        raise _Unchecked("wrong_snapshot")
    if reads.failure:
        raise _Unchecked(reads.failure)
    if payload.get("registry") == "unreachable":
        raise _Unchecked("registry_unreachable")
    props = submit["function"]["parameters"]["properties"]
    verdicts = props["rows"]["items"]["properties"]["verdict"]["enum"]
    if (
        not _is_review(payload)
        or not isinstance(payload.get("decision_changes"), bool)
        or not isinstance(payload.get("summary"), str)
        or any(
            not isinstance(row, dict)
            or row.get("verdict") not in verdicts
            or row.get("approval", "none") not in ("human", "none")
            for row in payload["rows"]
        )
    ):
        raise _Unchecked("invalid_submission")


def _check_verdicts(payload: dict[str, Any]) -> None:
    """Refuse an answer whose rows disagree with its own summary or approvals.

    A smaller addition is no finding, so ``decision_changes`` may count it or not.
    """
    rows = payload["rows"]
    changes = [row for row in rows if row["verdict"] in _CHANGE_VERDICTS]
    counted = [row for row in changes if not _is_smaller_addition(row)]
    if payload["decision_changes"] not in (bool(counted), bool(changes)) or any(
        (row["verdict"] in _UNAPPROVED_VERDICTS and row.get("approval") == "human")
        or (row["verdict"] == "changed-with-approval" and row.get("approval") != "human")
        for row in rows
    ):
        raise _Unchecked("invalid_submission")


def _check_evidence(reads: _DecisionReads) -> None:
    """Refuse an answer given before the seat was sent all it must compare."""
    if not reads.context_read:
        raise _Unchecked("missing_registry_evidence")
    if not reads.explanation_checked:
        raise _Unchecked("missing_frozen_evidence")
    if reads.unlisted():
        raise _Unchecked("records_not_listed")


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

    The record takes precedence for the source, attribution and date. Keep
    the seat's quote and leave rows without a visible record as supplied.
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
        except NotFound:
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


async def _repository_context(reader: Any, base: str) -> dict[str, str]:
    if reader is None:
        return {}
    investigate = await _file_at_base(reader, INVESTIGATE_PATH, base)
    decisions = await _file_at_base(reader, DECISIONS_PATH, base)
    candidates = {
        INVESTIGATE_PATH: review_mode_section(investigate) if investigate else None,
        DECISIONS_PATH: decisions,
    }
    return {path: text for path, text in candidates.items() if text and text.strip()}


async def _file_at_base(reader: Any, path: str, base: str) -> str | None:
    try:
        return await reader.file_content(path, base)
    except Exception:
        logger.info("decision pass could not read %s at base", path)
        return None


def _lines(text: str | None) -> list[str]:
    """Long text as JSON lines. A seat cannot read part of one very long line."""
    return (text or "").split("\n")


def _json_lines(value: Any) -> str:
    return json.dumps(value, default=str, indent=2)


def _prompt(
    context: dict[str, str],
    snapshot: Any,
    diff_text: str,
    known: dict[str, Any] | None = None,
) -> str:
    meta = snapshot.meta
    facts = {
        "mode": "review",
        "repo": f"{meta.owner}/{meta.repo}",
        "pr_number": meta.number,
        "base": meta.base_sha,
        "head": meta.head_sha,
        **(known or {}),
        "changed_paths": list(snapshot.changed_paths),
        "title": meta.title,
        "body": _lines(meta.description),
        "diff": _lines(diff_text),
        "repository_context": {path: _lines(text) for path, text in context.items()},
    }
    return json.dumps(facts, ensure_ascii=False, indent=2)


_DEFERRED = (
    "Not sent: the answers to this list of lookups are too large for one request. "
    "This lookup does not count as read. Ask for it again in your next reply, before "
    "the final answer, with fewer lookups in the list."
)
_NO_TEXT_LEFT = (
    "Not sent: this answer is larger than the text this check may still read. This "
    "lookup does not count as read. Use the short rows you have, and read no more "
    "full records."
)
_FINISH = (
    "This check has nearly used the text it may read. Request only pages of people's "
    "records you have not been sent. If there are none, reply now with the final answer."
)


class _DecisionReads:
    """The four review-mode reads. Write tools are not implemented."""

    def __init__(
        self,
        registry: Any,
        snapshot: Any,
        *,
        frozen_base: str | None = None,
        changed_paths: tuple[str, ...] = (),
        list_people: bool = False,
    ) -> None:
        meta = snapshot.meta
        self.registry = registry
        self.access = reviewer_context()
        self.repo = f"{meta.owner}/{meta.repo}"
        self.pr_number = meta.number
        self.head = meta.head_sha
        self.base = frozen_base
        self.changed_paths = changed_paths
        self.list_people = list_people
        # Ids of people's records this change needs, and of those already sent.
        self.people: set[str] = set()
        self.listed: set[str] = set()
        # Ids of people's records on the last page. None when it was refused.
        self._page_ids: list[str] | None = None
        self._groups: dict[str, dict[str, list[dict]]] = {}
        self.context_read = False
        self.explanation_checked = False
        self.failure = ""
        # Encoded bytes of answers the next request can still carry. None is no limit.
        self.room: int | None = None
        # Bytes the check may still send, after a last step. None is no limit.
        self.text_left: int | None = None

    def unlisted(self) -> int:
        """How many people's records the seat still has to be sent."""
        return len(self.people - self.listed) if self.list_people else 0

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        from mira.auto_review.store import encoded_bytes

        try:
            if name == "explain_pr_decisions":
                payload, checked = await self._explain(args)
                answer = _json_lines(payload)
            else:
                answer = await asyncio.to_thread(self._execute_sync, name, args)
                checked = (
                    name == "get_context"
                    and self._page_ids is not None
                    and self._context_repo(args) == self.repo
                )
            size = len(answer.encode("utf-8", "surrogatepass"))
            limit = mcp_limits.max_response_bytes()
            logger.info("decision check read tool=%s bytes=%d", name, size)
            if size > limit:
                # The seat never sees this answer, so it counts as no evidence.
                logger.warning(
                    "decision check read refused tool=%s bytes=%d limit=%d", name, size, limit
                )
                return json.dumps({"error": mcp_limits.oversize_text(name, size, limit)})
            if self.room is not None and encoded_bytes(answer) > self.room:
                logger.info(
                    "decision check read deferred tool=%s bytes=%d room=%d", name, size, self.room
                )
                return json.dumps({"error": _DEFERRED})
            if self.text_left is not None and size > self.text_left:
                logger.info(
                    "decision check read over text limit tool=%s bytes=%d left=%d",
                    name,
                    size,
                    self.text_left,
                )
                return json.dumps({"error": _NO_TEXT_LEFT})
            note_lookup(name, answer)
            if checked and name == "get_context":
                self.listed.update(self._page_ids or [])
            if checked and name == "explain_pr_decisions":
                self.explanation_checked = True
            elif checked:
                self.context_read = True
            return answer
        except NotFound:
            return json.dumps({"error": "NotFound"})
        except AccessDenied:
            self.failure = "registry_read_failed"
            return json.dumps({"error": "AccessDenied"})
        except Exception as exc:
            self.failure = "registry_read_failed"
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
        if name == "get_context" and "items" in shown:
            return _context_text(shown)
        if name == "search_decisions" and "items" in shown:
            shown = compact_results.search_items(shown)
        return _json_lines(shown)

    async def _explain(self, args: dict[str, Any]) -> tuple[Any, bool]:
        """The answer, and whether it is the evidence the check requires."""
        from mira.registry.questions import QuestionService

        repo = self._context_repo(args)
        try:
            number = int(args.get("pr_number") or self.pr_number)
        except (TypeError, ValueError, OverflowError):
            return {"error": "InvalidPullRequestNumber"}, False
        expected_head = str(args.get("expected_head_sha") or self.head)
        if self.base is not None and (
            repo != self.repo or number != self.pr_number or expected_head != self.head
        ):
            return {"error": "ExpectedFrozenPullRequest"}, False
        service = QuestionService(
            self.registry, present_answer=lambda reader, payload: present(reader.db, payload)
        )
        try:
            answer = await service.explain_pr_decisions(
                repo, number, self.access, expected_head_sha=expected_head
            )
        except AccessDenied:
            # Corpus access is optional when the reviewer has scoped context.
            return {"error": "AccessDenied"}, True
        if self.base is None:
            return answer, False
        pr = answer.get("pr") or {}
        if not pr.get("head_sha"):
            self.failure = "missing_frozen_evidence"
            return {"error": "MissingFrozenEvidence"}, False
        if (
            answer.get("revision_bound") is not True
            or pr.get("head_sha") != self.head
            or pr.get("base_sha") != self.base
        ):
            self.failure = "wrong_evidence_revision"
            return {"error": "WrongEvidenceRevision"}, False
        return answer, True

    def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        filters = {key: args.get(key) or None for key in ("concept", "repo", "path", "symbol")}
        filters["query"] = str(args.get("query") or "")
        filters_hash = hashlib.sha256(
            json.dumps(["review-decision-search", filters], sort_keys=True).encode()
        ).hexdigest()
        try:
            offset, expected_view, _ = decode_cursor(args.get("cursor"), filters_hash)
        except RegistryError as exc:
            return {"error": f"{exc}. Restart the search without a cursor."}

        # Keep the review's existing search order. The cursor describes the same
        # ordered set that this page is sliced from, even if other writes occur.
        items, _ = self.registry.search_page(
            **filters,
            statuses=None,
            access=self.access,
            match="any",
            viewer=NOBODY,
            for_judge=True,
        )
        end = offset + _SEARCH_PAGE_SIZE
        has_more = end < len(items)
        view = (
            hashlib.sha256(json.dumps([item["id"] for item in items]).encode()).hexdigest()
            if has_more or expected_view is not None
            else ""
        )
        if expected_view is not None and (expected_view != view or offset >= len(items)):
            return {"error": "Decision search results changed. Restart without a cursor."}
        return {
            "items": items[offset:end],
            "has_more": has_more,
            "next_cursor": encode_cursor(end, filters_hash, view, []) if has_more else None,
        }

    def _chain(self, args: dict[str, Any]) -> Any:
        decision_id = args.get("id")
        if not isinstance(decision_id, str) or not decision_id.strip():
            return {"error": "InvalidDecisionId"}
        return self.registry.chain(decision_id, self.access)

    def _context_repo(self, args: dict[str, Any]) -> str:
        repo = args.get("repo")
        if not isinstance(repo, str) or not repo:
            return self.repo
        return self.repo if repo.casefold() == self.repo.casefold() else repo

    def _context(self, args: dict[str, Any]) -> Any:
        """One page of the claims that apply, and what is left of each group."""
        self._page_ids = None
        made_by = args.get("made_by") or ""
        page = 1 if args.get("page") is None else args["page"]
        if made_by not in ("", "person", "agent"):
            return {"error": "made_by must be person or agent"}
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            return {"error": "page must be a whole number from 1"}
        own = self._context_repo(args) == self.repo
        groups = self._claims(args)
        if own:
            self.people.update(
                row["id"] for rows in groups.values() for row in rows if is_person_record(row)
            )
        entries = [
            (name, row)
            for name, rows in groups.items()
            for row in rows
            if not made_by or is_person_record(row) == (made_by == "person")
        ]
        start = (page - 1) * _CONTEXT_PAGE_SIZE
        shown = entries[start : start + _CONTEXT_PAGE_SIZE]
        rest = entries[start + _CONTEXT_PAGE_SIZE :]
        self._page_ids = [row["id"] for _, row in shown if is_person_record(row)]
        listed = self.listed.union(self._page_ids)
        return {
            "page": page,
            "pages": max(1, math.ceil(len(entries) / _CONTEXT_PAGE_SIZE)),
            "after_this_page": {
                name: {
                    "people": sum(1 for n, row in rest if n == name and is_person_record(row)),
                    "agents": sum(1 for n, row in rest if n == name and not is_person_record(row)),
                }
                for name in groups
            },
            "total": {
                name: {
                    "people": sum(1 for row in rows if is_person_record(row)),
                    "agents": sum(1 for row in rows if not is_person_record(row)),
                }
                for name, rows in groups.items()
            },
            **({"people_left": len(self.people - listed)} if own else {}),
            "items": [
                {**row, "group": name, "unresolved": self.registry.unresolved(row, self.access)}
                for name, row in shown
            ],
        }

    def _claims(self, args: dict[str, Any]) -> dict[str, list[dict]]:
        """The claims for these arguments, read once so that pages stay in step."""
        repo = self._context_repo(args)
        paths = [str(path) for path in args.get("paths") or []]
        if repo == self.repo:
            paths = list(dict.fromkeys([*self.changed_paths, *paths]))
        symbols = [str(symbol) for symbol in args.get("symbols") or []]
        concepts = [str(concept) for concept in args.get("concepts") or []]
        key = json.dumps([repo, sorted(paths), sorted(symbols), sorted(concepts)])
        if key not in self._groups:
            self._groups[key] = self.registry.context_groups(
                repo,
                paths,
                platform="github",
                symbols=symbols,
                concepts=concepts,
                access=self.access,
            )
        return self._groups[key]


def _context_text(payload: dict[str, Any]) -> str:
    """A page with one row on each line: a seat can read it in parts, in little text."""
    rows = []
    for row in payload["items"]:
        short = compact_results.decision_row(row)
        short.pop("url", None)
        if row.get("unresolved"):
            short["unresolved"] = row["unresolved"]
        rows.append({"group": row["group"], **{k: v for k, v in short.items() if v}})
    head = {key: value for key, value in payload.items() if key != "items"}
    lines = ",\n".join(json.dumps(row, default=str, ensure_ascii=False) for row in rows)
    return json.dumps(head)[:-1] + ', "items": [\n' + lines + "\n]}"


def _turn_room(turn: dict[str, Any]) -> int:
    """Encoded bytes left for lookup answers in the request that follows ``turn``."""
    from mira.auto_review import store

    return store.MAX_SEAT_BODY_BYTES - _TURN_HEADROOM_BYTES - store.encoded_bytes(turn)


async def _ask(
    llm: Any,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    reads: _DecisionReads,
    *,
    submitted: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    close_seconds: float = 30.0,
) -> dict[str, Any]:
    from mira.auto_review.store import encoded_bytes

    budget = send_budget.get()
    run = _active_run.get()
    if run is not None:
        close_seconds = min(close_seconds, run.close_seconds)
    reasks = 0
    try:
        for _step in range(MAX_STEPS):
            try:
                message = await _model_turn(llm, messages, tools, run)
            except _ModelTurnTimedOut:
                logger.info(
                    "decision model turn timed out after %d earlier messages", len(messages) - 2
                )
                # The list identifies its model session. Give the retry its own
                # identity while retaining all of the completed lookups.
                expired, messages = messages, messages.copy()
                await _end_transcript(llm, expired, close_seconds)
                message = await _model_turn(llm, messages, tools, run)
            calls = message.get("tool_calls") or []
            if not calls:
                rejected = message.get("rejected")
                if not rejected or reasks >= MAX_REASKS:
                    raise _Unchecked("no_submission")
                reasks += 1
                messages.append({"role": "user", "content": rejected})
                continue
            submit = _submit_call(calls)
            if submit is not None:
                payload = _parse_json(submit.get("arguments"))
                if not isinstance(payload, dict):
                    raise _Unchecked("invalid_submission")
                if submitted is not None:
                    await submitted(payload)
                if not (left := reads.unlisted()) or not reads.context_read or reasks >= MAX_REASKS:
                    return payload
                reasks += 1
                # Kept as a turn, so the model's session goes on and nothing is resent.
                messages.append(_turn(message, calls))
                messages += [
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id") or "",
                        "content": _not_listed(left),
                    }
                    for call in calls
                ]
                continue
            turn = _turn(message, calls)
            messages.append(turn)
            reads.room = _turn_room(turn)
            if budget is not None and budget.limit:
                reads.text_left = budget.left - _STEP_OVERHEAD_BYTES
            for call in calls:
                function = call.get("function") or {}
                parsed = _parse_json(function.get("arguments"))
                content = await reads.execute(
                    str(function.get("name") or ""),
                    parsed if isinstance(parsed, dict) else {},
                )
                answer = {
                    "role": "tool",
                    "tool_call_id": call.get("id") or "",
                    "content": content,
                }
                messages.append(answer)
                reads.room -= encoded_bytes(answer)
                if reads.text_left is not None:
                    reads.text_left -= len(content.encode("utf-8", "surrogatepass"))
            if reads.text_left is not None and budget and reads.text_left < budget.extra // 4:
                messages.append({"role": "user", "content": _FINISH})
        raise _Unchecked("step_cap")
    finally:
        await _end_transcript(llm, messages, close_seconds)


async def _model_turn(
    llm: Any,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    run: _Run | None,
) -> dict[str, Any]:
    if run is None:
        return await llm.complete_agentic(messages, tools=tools)
    run.model_turns += 1
    timer = asyncio.timeout(MODEL_TURN_SECONDS)
    cleanup = caller_closes_cancelled_turn.set(True)
    try:
        async with timer:
            return await llm.complete_agentic(messages, tools=tools)
    except TimeoutError as exc:
        if not timer.expired():
            raise
        run.model_turn_timeouts += 1
        raise _ModelTurnTimedOut("model_turn_timed_out") from exc
    finally:
        caller_closes_cancelled_turn.reset(cleanup)


_closing_transcripts: set[asyncio.Task[None]] = set()


async def _end_transcript(llm: Any, messages: list[dict[str, Any]], seconds: float) -> None:
    end = getattr(llm, "end_agentic", None)
    if end is None:
        return

    async def close() -> None:
        try:
            await end(messages)
        except Exception:
            logger.warning("decision pass session close failed", exc_info=True)

    task = asyncio.create_task(close())
    _closing_transcripts.add(task)
    task.add_done_callback(_closing_transcripts.discard)
    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
        if done:
            await task
        else:
            logger.warning("decision pass session close timed out")
    finally:
        # Unlike wait_for, this does not wait for the cancelled hook to unwind.
        if not task.done():
            task.cancel()


def _turn(message: dict[str, Any], calls: list[dict[str, Any]]) -> dict[str, Any]:
    return {"role": "assistant", "content": message.get("content") or "", "tool_calls": calls}


def _not_listed(left: int) -> str:
    return (
        f"The final answer is not accepted yet: {left} people's records that apply to this "
        "change have not been sent to you. Ask get_context for them with made_by set to "
        "person, all pages, with the same paths, symbols and concepts as before. Then "
        "compare them and send the full final answer again."
    )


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


def _print(payload: dict[str, Any], script: str, node: str | None) -> str:
    if node:
        return split_cli(_run_node(node, script, payload))[0]
    return format_decisions(payload)[0]


def _run_node(node: str, script: str, payload: Any) -> str:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "decisions-summary.mjs"
        path.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [node, str(path)],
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

    The packaged printer returns no findings. This also accepts older
    printer output containing an FYI line or the blocker badge.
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
    earlier decision prints the decision note. A major change nobody asked for
    prints the new-behavior note. A change a person asked for, and a smaller
    addition, print nothing. The
    findings are the changes that stop the merge, for a review that posts one body.
    Neither names registry ids or verdicts.
    """
    if not _is_review(payload):
        return UNCHECKED, ""
    conflicts, additions = _notes(payload["rows"])
    notes = [_conflict_note(note) for note in conflicts]
    notes.extend(_addition_note(note) for note in additions)
    lines = ["## Decisions", ""]
    rows = [row for row in payload["rows"] if isinstance(row, dict)]
    unscreened = any(_unscreened(row) for row in rows)
    hidden = any(_screened_out(row) for row in rows)
    if notes:
        lines.append("\n\n".join(notes))
    if hidden:
        notice = _SOME_SMALL if notes or unscreened else _ONLY_SMALL
        lines.append("\n" + notice if notes else notice)
    if not notes and not hidden and not unscreened:
        lines.append("No decision changes.")
    if unscreened:
        lines.append(_NOT_SCREENED if lines[-1] == "" else "\n" + _NOT_SCREENED)
    findings = [
        _blocker(note, _CONFLICT_TITLE, _conflict_facts(note), _CONFLICT_REMEDY)
        for note in conflicts
        if note["stops"]
    ]
    findings.extend(
        _blocker(note, _ADDITION_TITLE, _addition_facts(note), _ADDITION_REMEDY)
        for note in additions
        if note["stops"]
    )
    return "\n".join(lines), "\n\n".join(findings)


def _notes(rows: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The conflicts and the unrequested additions of ``rows``, one per behavior change."""
    conflicts: list[dict[str, Any]] = []
    additions: list[dict[str, Any]] = []
    for item in rows:
        row = item if isinstance(item, dict) else {}
        verdict = _one_line(row.get("verdict"))
        if verdict in _CONFLICT_VERDICTS:
            if not (_screened_out(row) or _unscreened(row)):
                _merge_conflict(conflicts, row)
        elif verdict in _NEW_BEHAVIOR_VERDICTS and _is_new_behavior(row):
            _merge_addition(additions, row)
    # One note per change. A conflict that no longer blocks never hides new behavior that does.
    blocking = {note["key"] for note in additions if note["stops"]}
    conflicts = [note for note in conflicts if note["stops"] or note["key"] not in blocking]
    taken = {note["key"] for note in conflicts}
    return conflicts, [note for note in additions if note["key"] not in taken]


_CONFLICT_VERDICTS = frozenset({"contradicted-without-approval"})
_NEW_BEHAVIOR_VERDICTS = frozenset({"extrapolates", "extrapolated-without-approval"})
_UNAPPROVED_VERDICTS = _CONFLICT_VERDICTS | _NEW_BEHAVIOR_VERDICTS
_CHANGE_VERDICTS = _UNAPPROVED_VERDICTS | {"changed-with-approval", "implicitly-superseded"}
_VERDICT_WORDS = re.compile(
    r"\b(?:contradicted-without-approval|extrapolated-without-approval|"
    r"changed-with-approval|implicitly-superseded)\b"
)
_REGISTRY_ID = re.compile(r"\b(?:reg|dec|cpt|evd|doc)_[A-Za-z0-9_]+")
_SAFE_SOURCE_URL = re.compile(r"https?://[^\s()<>\[\]`]+", re.IGNORECASE)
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
_UNNAMED_PERSON = "a person (name not recorded)"
_NO_PLACE = "the pull request as a whole"
_BLOCKS = "blocks the merge until settled"
_NO_EFFECT = "for information, does not block"
_ONLY_SMALL = "No large decision changes. Smaller ones were screened out."
_SOME_SMALL = "Smaller decision changes were screened out."
_NOT_SCREENED = "A possible conflict with a past decision was not screened, so it is not shown."
_GO_ON = "Next: write it as an assumption in the pull request description and go on."
_CONFLICT_TITLE = "This change departs from an earlier decision"
_CONFLICT_REMEDY = "Follow the earlier decision, or have a person decide to change it."
_ADDITION_TITLE = "New behavior nobody asked for"
_ADDITION_REMEDY = "Remove this behavior, or have a person decide to keep it."


def _is_smaller_addition(row: dict[str, Any]) -> bool:
    return (
        _one_line(row.get("verdict")) in _NEW_BEHAVIOR_VERDICTS
        and _one_line(row.get("major_change")) == "none"
    )


def _is_new_behavior(row: dict[str, Any]) -> bool:
    """Whether the row is a major change no person asked for or said yes to.

    A smaller addition (``major_change`` is ``none``) is no finding. A row that
    names no size still counts, so an incomplete answer cannot hide a major one.
    """
    return (
        row.get("requested") is not True
        and row.get("approval") != "human"
        and not _is_smaller_addition(row)
    )


def _addition_stops(row: dict[str, Any]) -> bool:
    """New behavior stops the merge only while the decision checks are on."""
    new = _one_line(row.get("verdict")) in _NEW_BEHAVIOR_VERDICTS and _is_new_behavior(row)
    return new and decision_checks.on()


def _stops(row: dict[str, Any]) -> bool:
    """Whether the reviewer's steps say that this conflict stops the merge.

    A row without them is a note, unless the decision checks are on. With them on, a small
    conflict is a note too. ``passed``: the owner accepted these words, which never covers a
    protected rule. With the checks on it does not cover a row without valid steps either:
    nothing says whether that is a protected rule.
    ``stops`` in decisions-summary.mjs is the same rule.
    """
    steps = _steps(row)
    if steps is None:
        if decision_checks.on():
            return True
        steps = _known_stop(row)
        if steps is None:
            return False
    answer = "supersede" if row.get("passed") is True else ""
    return screening.screen(steps, answer=answer).action == "stop"


def _steps(row: dict[str, Any]) -> dict | None:
    """The reviewer's steps, or None when one is missing or not valid."""
    try:
        return screening.read(row.get("screening"))
    except ValueError:
        return None


def _known_stop(row: dict[str, Any]) -> dict | None:
    """The steps of a row that is not complete and still shows a protected rule or a prohibition.

    Such a conflict stops the merge whatever it would cost, so ``stakes`` can be missing. A
    prohibition stops it whatever kind of rule it is, so then ``protected`` and ``standing_rule`` can be missing too.
    """
    given = _field(row.get("screening"))
    if given.get("same_subject") is not True or given.get("both_hold") is not False:
        return None
    standing = given.get("standing_rule") is True
    known = given.get("protected") in screening.PROTECTED
    prohibits = given.get("prohibits_exact_action") is True
    if not (known and standing or prohibits):
        return None
    protected = given["protected"] if known else "none"
    return screening.read(
        {
            **given,
            "standing_rule": standing,
            "protected": protected,
            "prohibits_exact_action": prohibits,
            "stakes": [],
        }
    )


def _screened_out(row: dict[str, Any]) -> bool:
    """Whether the reviewer's steps say that this conflict is not real or not large.

    Only a real, large one reaches a person.
    ``screenedOut`` in decisions-summary.mjs is the same rule.
    """
    if _one_line(row.get("verdict")) not in _CONFLICT_VERDICTS or decision_checks.on():
        return False
    steps = _steps(row)
    return steps is not None and screening.settled(steps).step in screening.SMALL


def _unscreened(row: dict[str, Any]) -> bool:
    """Whether nothing says if this conflict is real and large. One line says so.

    ``unscreened`` in decisions-summary.mjs is the same rule.
    """
    if _one_line(row.get("verdict")) not in _CONFLICT_VERDICTS or decision_checks.on():
        return False
    return _steps(row) is None and _known_stop(row) is None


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
            note["chooser"] = _better_chooser(note["chooser"], _conflict_chooser(row))
            note["decisions"].append(_one_line(row.get("decision_id")))
            if _stops(row) and not note["stops"]:
                note.update(stops=True, row=row)
            return
    notes.append(
        {
            "key": key,
            "behavior": behavior,
            "earlier": [earlier],
            "decisions": [_one_line(row.get("decision_id"))],
            "chooser": _conflict_chooser(row),
            "row": row,
            "stops": _stops(row),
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
            note["chooser"] = _better_chooser(note["chooser"], _addition_chooser(row))
            if _addition_stops(row) and not note["stops"]:
                note.update(stops=True, row=row)
            return
    notes.append(
        {
            "key": key,
            "behavior": behavior,
            "chooser": _addition_chooser(row),
            "closest": [closest] if closest else [],
            "row": row,
            "stops": _addition_stops(row),
        }
    )


def _conflict_note(note: dict[str, Any]) -> str:
    effect = _BLOCKS if note["stops"] else _NO_EFFECT
    title = f"\u2139\ufe0f Decision note ({effect})"
    next_step = [] if note["stops"] else ["Next: go on with the work."]
    return _HARD_BREAK.join([title, *_conflict_facts(note), *next_step])


def _conflict_facts(note: dict[str, Any]) -> list[str]:
    return [
        f"What this PR changes: {note['behavior'] or _NOT_DESCRIBED}",
        *(f"Earlier decision: {text}" for text in note["earlier"]),
        f"Who chose this PR's version: {note['chooser'] or 'not recorded'}",
    ]


def _addition_note(note: dict[str, Any]) -> str:
    effect = _BLOCKS if note["stops"] else _NO_EFFECT
    title = f"\u2139\ufe0f {_ADDITION_TITLE} ({effect})"
    go_on = [] if note["stops"] else [_GO_ON]
    return _HARD_BREAK.join([title, *_addition_facts(note), *go_on])


def _addition_facts(note: dict[str, Any]) -> list[str]:
    return [
        f"What this PR adds: {note['behavior'] or _NOT_DESCRIBED}",
        f"Chosen by: {note['chooser'] or 'not recorded'}",
        *(f"Closest thing a person asked for: {text}" for text in note["closest"]),
    ]


def _blocker(note: dict[str, Any], title: str, facts: list[str], remedy: str) -> str:
    place = _clean(note["row"].get("file_anchor")) or _NO_PLACE
    return "\n".join([_BADGE, place, title, "", _HARD_BREAK.join(facts), "", remedy])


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


def _better_chooser(current: str, incoming: str) -> str:
    def rank(label: str) -> int:
        if not label:
            return 0
        if label in {"the coding agent", _AGENT_AUTHOR} or label.startswith(_UNNAMED_PERSON):
            return 1
        return 2 if label.startswith("the coding agent (") else 3

    return incoming if rank(incoming) > rank(current) else current


def _person_label(chosen: dict[str, Any]) -> str:
    person = _clean(chosen.get("person")) or _UNNAMED_PERSON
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
    if not 1 <= month <= 12 or not 1 <= day <= monthrange(year, month)[1]:
        return text
    return f"{_MONTHS[month - 1]} {day}, {year}"


def _url(value: Any) -> str:
    """A source link. A link that carries a registry id is not shown."""
    url = _one_line(value)
    if not _SAFE_SOURCE_URL.fullmatch(url) or _REGISTRY_ID.search(url):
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


def _confidence(row: dict[str, Any]) -> float:
    """The reviewer's own confidence. None given is 0, shown as "not given"; never made up."""
    value = row.get("confidence")
    if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1:
        return float(value)
    return 0.0


def _evidence_anchor(
    row: dict[str, Any], diff: decision_carry.DiffLines
) -> tuple[decision_carry.Place | None, str]:
    place = decision_carry.place_of(row.get("file_anchor"))
    return diff.anchor(place, str(row.get("pr_clause") or "").strip())


def _basis(
    note: dict[str, Any], diff: decision_carry.DiffLines | None, *, conflict: bool
) -> dict[str, Any]:
    """What the finding is about, for the next version. {} when its lines cannot be told apart."""
    if diff is None:
        return {}
    row = note["row"]
    place, clause = _evidence_anchor(row, diff)
    lines = diff.basis(place)
    if not lines:
        return {}
    if claim := _one_line(row.get("repeats")):
        lines["repeats"] = claim
    lines["clause"] = clause
    lines["behavior"] = _behavior_key(_behavior(row))
    lines["behavior_text"] = _behavior(row)
    if conflict:
        decisions = sorted({decision for decision in note["decisions"] if decision})
        return {**lines, "decisions": decisions} if decisions else {}
    return {**lines, "kind": _one_line(note["row"].get("major_change"))}


def _required(
    row: dict[str, Any],
    title: str,
    facts: list[str],
    remedy: str,
    decision_id: str = "",
    basis: dict[str, Any] | None = None,
) -> ReviewComment:
    path, line = _anchor_of(row)
    return ReviewComment(
        path=path,
        line=line,
        end_line=None,
        severity=Severity.BLOCKER,
        category="other",
        title=title,
        body="\n".join([*facts, "", remedy]),
        confidence=_confidence(row),
        source_pass="decisions",
        decision_required=True,
        decision_id=decision_id,
        decision_basis=basis or {},
    )


def required_comments(
    payload: Any, *, finished: bool = True, diff: decision_carry.DiffLines | None = None
) -> list[ReviewComment]:
    """One required-decision Blocker per change that breaks a protected rule or a prohibition.

    With the decision checks on, also per change that contradicts a decision and per major
    change nobody asked for. A check that did not finish may not have read the decision
    that asks for new behavior, so it reports contradictions only.

    Any other change is a note in the Decisions section. Printer text (an older base
    script's FYI line or badge) is never posted. The finding is built from the rows.
    ``finish_review`` anchors it on a diff line. ``diff`` is the pull request's diff: with it,
    each finding keeps the text of its lines, so that it can carry to the next version.
    """
    if not _is_review(payload):
        return []
    rows = [
        row
        for row in payload["rows"]
        if isinstance(row, dict)
        and not (
            _one_line(row.get("verdict")) in _CONFLICT_VERDICTS and row.get("approval") == "human"
        )
    ]
    conflicts, additions = _notes(rows)
    comments = [
        _required(
            note["row"],
            _CONFLICT_TITLE,
            _conflict_facts(note),
            _CONFLICT_REMEDY,
            _one_line(note["row"].get("decision_id")),
            _basis(note, diff, conflict=True),
        )
        for note in conflicts
        if note["stops"]
    ]
    if finished:
        # The nearest decision does not cover the behavior, so the finding names none.
        comments.extend(
            _required(
                note["row"],
                _ADDITION_TITLE,
                _addition_facts(note),
                _ADDITION_REMEDY,
                basis=_basis(note, diff, conflict=False),
            )
            for note in additions
            if note["stops"]
        )
    return comments
