"""Review passes that run alongside the main chunked review.

Each pass takes an `LLMProviderProtocol` and the input it needs; none touches the
ReviewEngine instance. Most route through the configured indexing model so
the heavyweight review model isn't paying for verification work.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json as _json
import logging
from collections import Counter
from collections.abc import Callable

from mira import decision_checks
from mira.config import load_config
from mira.dashboard.models_config import llm_config_for
from mira.exceptions import ResponseParseError, ReviewOutputExhausted, ReviewTurnTimeout
from mira.llm import create_llm
from mira.llm.base import LLMProviderProtocol
from mira.llm.prompts.review import (
    build_dependency_review_prompt,
    build_security_review_prompt,
)
from mira.llm.response_parser import (
    convert_to_review_comments,
    loads_lenient,
    parse_llm_response,
)
from mira.llm.tool_schemas import SUBMIT_CRITIQUE_TOOL, submit_review_tool
from mira.models import KeyIssue, ReviewComment, Severity, WalkthroughResult
from mira.review_text import independent_of_checks_rule, is_ci_config_path, strip_check_status
from mira.tracing import review_usage

logger = logging.getLogger(__name__)

_MAX_REVIEW_SUMMARY_CHARS = 2_000
_MAX_REVIEW_SUMMARY_TOKENS = 512
_SUMMARY_TRUNCATION_MARKER = " … [summary truncated]"


def cap_review_summary(text: str) -> str:
    text = text.strip()
    if len(text) <= _MAX_REVIEW_SUMMARY_CHARS:
        return text

    content_limit = _MAX_REVIEW_SUMMARY_CHARS - len(_SUMMARY_TRUNCATION_MARKER)
    prefix = text[:content_limit].rstrip()
    boundary = max(prefix.rfind(" "), prefix.rfind("\n"), prefix.rfind("\t"))
    if boundary > 0:
        prefix = prefix[:boundary].rstrip()
    return prefix + _SUMMARY_TRUNCATION_MARKER


# One agentic review chunk: at most this many model steps and this many
# read_file/grep_repo lookups, however the lookups are batched across steps.
AGENTIC_MAX_STEPS = 6
AGENTIC_MAX_LOOKUPS = 6


async def agentic_review_loop(
    llm: LLMProviderProtocol,
    messages: list[dict],
    executor: object,
    *,
    max_steps: int = AGENTIC_MAX_STEPS,
    max_lookups: int = AGENTIC_MAX_LOOKUPS,
    submit_tool: dict | None = None,
) -> str:
    """Run an agentic tool-use loop until the LLM submits a review.

    Hands the model `read_file` and `grep_repo` alongside the terminal
    `submit_review` tool. One step may request several lookups; all of them
    run and every result returns in the next step. The loop stops after
    ``AGENTIC_MAX_STEPS`` steps, and runs at most ``AGENTIC_MAX_LOOKUPS``
    lookups in total: a lookup past the cap is answered "not run" so every
    call still gets a result. Returns the JSON args of the final
    `submit_review` call (same shape `llm.review` returns), or "" if the
    loop exited without one — caller falls back to a forced single-tool call.
    """
    from mira.llm.agentic_tools import AGENTIC_TOOLS

    tools = [*AGENTIC_TOOLS, submit_tool or submit_review_tool()]
    convo: list[dict] = [dict(m) for m in messages]
    if convo and convo[0].get("role") == "system":
        convo[0]["content"] = (
            convo[0]["content"] + "\n\n## Tools\n\n"
            "You have two helpers for "
            "cross-file checks: `read_file(path)` and "
            "`grep_repo(pattern, path_glob?, path_only?)`. Use them when, "
            "and ONLY when, you need to verify a cross-file claim before "
            "filing a comment (e.g. *does the called function actually "
            "raise X?*, *is this symbol defined elsewhere?*). Don't browse — "
            "fetch what you specifically need. Skip the tools entirely if "
            "the diff alone is enough. Request every lookup you need in the "
            "same step: they all run, and all results come back together. "
            f"You get at most {max_lookups} lookups for this review. "
            "Once you're ready, call `submit_review` with all your findings."
        )

    try:
        return await _agentic_steps(llm, convo, executor, tools, max_steps, max_lookups)
    finally:
        # A provider that keeps one session per transcript closes it here.
        end = getattr(type(llm), "end_agentic", None)
        if inspect.iscoroutinefunction(end):
            try:
                await llm.end_agentic(convo)  # type: ignore[attr-defined]
            except Exception as exc:
                logger.warning("Agentic session close failed: %s", exc)


async def _agentic_steps(
    llm: LLMProviderProtocol,
    convo: list[dict],
    executor: object,
    tools: list[dict],
    max_steps: int,
    max_lookups: int,
) -> str:
    lookups = 0
    for step in range(max_steps):
        try:
            msg = await llm.complete_agentic(convo, tools=tools)
        except (ReviewOutputExhausted, ReviewTurnTimeout):
            raise
        except Exception as exc:
            logger.warning("Agentic step %d failed: %s", step + 1, exc)
            return ""

        tool_calls = msg.get("tool_calls") or []
        content = msg.get("content") or ""

        if not tool_calls:
            logger.debug(
                "Agentic loop exited at step %d without submit_review (content=%d chars)",
                step + 1,
                len(content),
            )
            return ""

        for call in tool_calls:
            fn = call.get("function") or {}
            if fn.get("name") == "submit_review":
                return fn.get("arguments") or ""

        convo.append(
            {
                "role": "assistant",
                "content": content,
                "tool_calls": tool_calls,
            }
        )

        requests: list[tuple[str, dict]] = []
        for call in tool_calls:
            fn = call.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args = _json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                args = {}
            requests.append((fn.get("name") or "", args))
        prefetch = getattr(executor, "prefetch", None)

        for at, (call, (name, args)) in enumerate(zip(tool_calls, requests, strict=True)):
            if lookups >= max_lookups:
                tool_result = (
                    f"[not run: this review's {max_lookups}-lookup cap is used up; "
                    "submit your review now]"
                )
            else:
                if prefetch is not None:
                    # Best effort: the lookup itself reports a file that cannot be read.
                    with contextlib.suppress(Exception):
                        await prefetch(requests[at : at + max_lookups - lookups])
                lookups += 1
                tool_result = await executor.execute(name, args)  # type: ignore[attr-defined]
                if not msg.get("reused"):
                    review_usage.note_lookup(name, tool_result)
            convo.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id") or "",
                    "content": tool_result,
                }
            )

    logger.debug("Agentic loop hit %d-step cap without submit_review", AGENTIC_MAX_STEPS)
    return ""


def _indexing_llm(fallback: LLMProviderProtocol) -> LLMProviderProtocol:
    """Build an indexing-tier provider, falling back to ``fallback`` on error."""
    try:
        return create_llm(llm_config_for("indexing", load_config().llm))
    except Exception:
        return fallback


def _security_llm(fallback: LLMProviderProtocol) -> LLMProviderProtocol:
    """Build a security-tier provider, falling back to ``fallback`` on error."""
    try:
        return create_llm(llm_config_for("security", load_config().llm))
    except Exception:
        return fallback


async def security_review_pass(
    llm: LLMProviderProtocol,
    files: list,
    narrowed: list,
    pr_title: str = "",
    security_llm: LLMProviderProtocol | None = None,
    agentic_executor_factory: Callable[[], object] | None = None,
    incremental: bool = False,
) -> list[ReviewComment]:
    """Dedicated security review on the security tier (``security_model`` → review model).

    Runs in parallel with the main review. Propagates an exhausted turn
    timeout so automatic reviews can retry from saved answers. Other
    failures return ``[]`` if the fallback also fails.

    `narrowed` is `files` with migrations/lockfiles/specs stripped (caller
    decides what counts); falls back to `files` if `narrowed` is empty.

    `security_llm`, when passed, is the caller's already-built security-tier
    provider; otherwise one is constructed from ``load_config()``.

    `agentic_executor_factory`, when passed, builds one fresh tool executor
    per chunk so the pass can run the agentic read_file/grep_repo loop
    (falling back to the one-shot call when the loop bails).
    """
    if not files:
        return []

    target_files = narrowed or files
    if not target_files:
        return []
    sec_llm = security_llm or _security_llm(llm)

    budget = int(load_config().llm.max_context_tokens * 0.75)
    from mira.core.chunker import chunk_files

    chunks = chunk_files(
        target_files,
        budget,
        provider=sec_llm if hasattr(sec_llm, "count_tokens") else None,
    )
    if len(chunks) <= 1:
        return await _security_scan_once(
            sec_llm,
            llm,
            target_files,
            pr_title,
            executor=agentic_executor_factory() if agentic_executor_factory else None,
            incremental=incremental,
        )

    logger.info(
        "Security pass: splitting %d files into %d chunks (single-call budget %d tokens)",
        len(target_files),
        len(chunks),
        budget,
    )
    sem = asyncio.Semaphore(load_config().review.max_concurrent_chunks)
    timed_out = False

    async def _bounded(chunk_files_list: list) -> list[ReviewComment]:
        nonlocal timed_out
        async with sem:
            if timed_out:
                return []
            try:
                return await _security_scan_once(
                    sec_llm,
                    llm,
                    chunk_files_list,
                    pr_title,
                    executor=agentic_executor_factory() if agentic_executor_factory else None,
                    incremental=incremental,
                )
            except ReviewTurnTimeout:
                timed_out = True
                raise

    tasks = [asyncio.create_task(_bounded(c.files)) for c in chunks]
    await drain_review_tasks(*tasks)
    return [comment for task in tasks for comment in task.result()]


async def drain_review_tasks(*tasks: asyncio.Task) -> None:
    """Let started calls save their answers before propagating any error."""
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, ReviewTurnTimeout):
            raise result
    for result in results:
        if isinstance(result, BaseException):
            raise result


async def _security_scan_once(
    sec_llm: LLMProviderProtocol,
    fallback_llm: LLMProviderProtocol,
    files: list,
    pr_title: str,
    executor: object | None = None,
    incremental: bool = False,
) -> list[ReviewComment]:
    """Run the security scan on a single chunk of files.

    When ``executor`` is given, the agentic tool-use loop runs first on the
    security-tier provider. Whether it bails (returns "") or raises
    (executor bug, uncaught tool error), the one-shot call below is the
    floor; the existing ``except`` path then retries on ``fallback_llm``,
    so the pass still returns ``[]`` on total failure rather than
    propagating into the main review. An exhausted turn timeout propagates
    directly because the provider has already used its timeout retry.
    """
    messages = build_security_review_prompt(files=files, pr_title=pr_title, incremental=incremental)
    raw = ""
    if executor is not None:
        try:
            raw = await agentic_review_loop(sec_llm, messages, executor)
        except ReviewTurnTimeout:
            raise
        except Exception as exc:
            logger.warning(
                "Security pass agentic loop failed (%s); falling back to one-shot",
                exc,
            )
            raw = ""
    try:
        if not raw:
            raw = await sec_llm.complete_with_tools(
                messages=messages,
                tools=[submit_review_tool()],
                temperature=0.0,
            )
    except ReviewTurnTimeout:
        raise
    except Exception as exc:
        # Retry on the main LLM rather than drop the security pass entirely.
        if sec_llm is not fallback_llm:
            logger.warning(
                "Security pass on security tier failed (%s); retrying on review LLM",
                exc,
            )
            try:
                raw = await fallback_llm.complete_with_tools(
                    messages=messages,
                    tools=[submit_review_tool()],
                    temperature=0.0,
                )
            except ReviewTurnTimeout:
                raise
            except Exception as exc2:
                logger.warning("Security review pass failed: %s", exc2)
                return []
        else:
            logger.warning("Security review pass failed: %s", exc)
            return []

    try:
        parsed = parse_llm_response(raw)
        comments = convert_to_review_comments(parsed, diff_files=files, undecided_as_note=False)
    except ResponseParseError as exc:
        logger.warning("Security review pass parse error: %s", exc)
        return []
    except Exception as exc:
        logger.warning("Security review pass conversion failed: %s", exc)
        return []

    for c in comments:
        if not c.category or c.category != "security":
            c.category = "security"
        c.source_pass = "security"
    if comments:
        logger.info("Security pass produced %d candidate comment(s)", len(comments))
    return comments


async def dependency_review_pass(
    llm: LLMProviderProtocol,
    manifest_files: list,
    existing_packages: list[str] | None = None,
    pr_title: str = "",
    indexing_llm: LLMProviderProtocol | None = None,
    incremental: bool = False,
) -> list[ReviewComment]:
    """Flag newly-added dependencies that duplicate an existing one.

    Runs in parallel with the main review over only the changed manifest files
    (caller filters those out). ``existing_packages`` is the set of dependency
    names already declared in the repo (from the index) so the model can spot a
    new package that overlaps one already present.

    Returns ``[]`` when no manifest changed or on any failure, so a transient
    LLM/API error doesn't kill the main review. Mirrors ``security_review_pass``.
    """
    if not manifest_files:
        return []

    dep_llm = indexing_llm or _indexing_llm(llm)

    messages = build_dependency_review_prompt(
        files=manifest_files,
        existing_packages=existing_packages,
        pr_title=pr_title,
        incremental=incremental,
    )
    try:
        raw = await dep_llm.complete_with_tools(
            messages=messages,
            tools=[submit_review_tool()],
            temperature=0.0,
        )
    except Exception as exc:
        # Retry on the main LLM rather than drop the pass entirely.
        if dep_llm is not llm:
            logger.warning(
                "Dependency pass on indexing tier failed (%s); retrying on review LLM",
                exc,
            )
            try:
                raw = await llm.complete_with_tools(
                    messages=messages,
                    tools=[submit_review_tool()],
                    temperature=0.0,
                )
            except Exception as exc2:
                logger.warning("Dependency review pass failed: %s", exc2)
                return []
        else:
            logger.warning("Dependency review pass failed: %s", exc)
            return []

    try:
        parsed = parse_llm_response(raw)
        comments = convert_to_review_comments(parsed, diff_files=manifest_files)
    except ResponseParseError as exc:
        logger.warning("Dependency review pass parse error: %s", exc)
        return []
    except Exception as exc:
        logger.warning("Dependency review pass conversion failed: %s", exc)
        return []

    for c in comments:
        c.category = "dependency"
    if comments:
        logger.info("Dependency pass produced %d candidate comment(s)", len(comments))
    return comments


_MAX_HUNK_EVIDENCE_CHARS = 1200


def _hunk_evidence(comment: ReviewComment, diff_files: list | None) -> str:
    """The diff hunk(s) covering a comment's lines — the critic's real evidence."""
    if not diff_files:
        return ""
    file = next((f for f in diff_files if f.path == comment.path), None)
    if file is None:
        return ""
    end = comment.end_line or comment.line
    parts = []
    for h in file.hunks:
        h_end = h.target_start + max(h.target_length, 1) - 1
        if comment.line <= h_end and h.target_start <= end:
            parts.append(h.content)
    text = "\n".join(parts)
    if len(text) > _MAX_HUNK_EVIDENCE_CHARS:
        text = text[:_MAX_HUNK_EVIDENCE_CHARS] + "…"
    return text


def _critique_keep(verdict: dict, comment: ReviewComment) -> bool:
    """Deterministic keep rule over the critic's evidence grade.

    The dial lives here, in code, so precision/recall tradeoffs are tunable
    against the benchmark harness instead of buried in prompt wording.
    """
    evidence = verdict.get("evidence")
    if evidence == "proven":
        return True
    if evidence == "plausible":
        # Real findings that depend on code the critic can't see land here. The
        # drafter's own confidence already passed the noise-filter floor, so a
        # second, stricter confidence cut only deletes them.
        return comment.severity >= Severity.WARNING
    if evidence in ("unsupported", "speculative"):
        # speculative: the failure rests on an assumption the comment does not
        # ground in code (a hypothetical caller or test, a guessed environment,
        # behaviour the code says it intends) or asks for hygiene, not a fix.
        return False
    # Older binary shape (model fallback): honor it.
    return verdict.get("keep") is True


async def self_critique(
    llm: LLMProviderProtocol,
    comments: list[ReviewComment],
    learned_rules: list[str] | None = None,
    custom_rules: list[dict[str, str]] | None = None,
    indexing_llm: LLMProviderProtocol | None = None,
    diff_files: list | None = None,
    audit: list[dict] | None = None,
) -> list[ReviewComment]:
    """Grade each draft comment's evidence and drop the unsupported ones.

    The critic grades evidence (proven / plausible / unsupported) rather
    than making keep/drop calls — an adversarial "find why this is wrong"
    framing systematically kills subtle-but-real findings. The keep rule
    is applied in code afterwards.

    `diff_files`, when passed, lets the critic see the actual hunks each
    comment targets instead of judging from the truncated citation alone.

    Team-documented preferences (learned + custom rules) are surfaced to the
    critic so it doesn't drop comments that align with them as "style nits".

    `indexing_llm`, when passed, is the caller's already-built indexing-tier
    provider; otherwise one is constructed from ``load_config()``.
    """
    if not comments:
        return comments

    draft_lines = []
    for i, c in enumerate(comments):
        cited = (c.existing_code or "").strip()
        if len(cited) > 400:
            cited = cited[:400] + "…"
        entry = (
            f"[{i}] {c.path}:{c.line} — {c.severity.name} / {c.category}\n"
            f"    Title: {c.title}\n"
            f"    Body:  {(c.body or '').strip()[:500]}\n"
            f"    Cites: {cited or '(no code citation)'}\n"
        )
        hunk = _hunk_evidence(c, diff_files)
        if hunk:
            entry += f"    Diff hunk:\n{hunk}\n"
        draft_lines.append(entry)

    rules_block = ""
    rule_texts: list[str] = list(learned_rules or [])
    for r in custom_rules or []:
        title = (r.get("title") or "").strip()
        content = (r.get("content") or "").strip()
        rule_texts.append(f"{title}: {content}" if title else content)
    if rule_texts:
        rules_block = (
            "## Team preferences (do NOT grade comments that enforce these as unsupported)\n\n"
            + "\n".join(f"- {t}" for t in rule_texts)
            + "\n\n"
        )

    critic_prompt = (
        "You are grading draft PR comments produced by another reviewer. "
        "For each comment, grade how well the shown code supports the "
        "claimed issue:\n\n"
        "- `proven` — the shown code demonstrates the issue and the "
        "reasoning is correct.\n"
        "- `plausible` — consistent with the shown code but depends on "
        "behaviour or code not shown (cross-file contracts, runtime "
        "values). Real findings often land here; this is a valid grade, "
        "not a failure.\n"
        "- `unsupported` — the shown code contradicts the claim, the "
        "language-semantics reasoning is wrong (e.g. 'decorator only "
        "registers last route' — stacked decorators register both), or "
        "it's a style preference dressed up as an issue.\n"
        "- `speculative` — the claimed failure needs something the comment "
        "does not show in code: a hypothetical future caller or test, a guess "
        "about the deployed environment or data, or a reading that treats a "
        "change the code or its comments say is intended as a regression. Also use it "
        "for requests for tests, cleanup, or hygiene that name no wrong "
        "behaviour in the code as written.\n\n"
        "A claim about how a language, library, database, or framework behaves "
        "(a function signature, a default type conversion, an error it raises) "
        "is not 'code not shown'. Check it against what you know: if the "
        "platform does not behave that way, grade `unsupported`.\n\n"
        "Grade the evidence; do NOT construct counter-arguments. A subtle "
        "issue clearly visible in the code (a predicate with side effects, "
        "an idiom misuse) is `proven` even if reasonable people might ship "
        "it anyway. A concrete failure traced through the shown code that "
        "depends on an unshown contract stays `plausible`.\n\n"
        + rules_block
        + "## Draft comments\n\n"
        + "\n".join(draft_lines)
    )

    critic_llm = indexing_llm or _indexing_llm(llm)

    try:
        raw = await critic_llm.complete_with_tools(
            messages=[{"role": "user", "content": critic_prompt}],
            tools=[SUBMIT_CRITIQUE_TOOL],
            temperature=0.0,
        )
        data = loads_lenient(raw) if raw else {}
        if data is None:
            data = {}
    except Exception as exc:
        logger.warning("Self-critique LLM call failed: %s. Keeping all drafts.", exc)
        return comments

    verdicts = data.get("verdicts") or []
    if not isinstance(verdicts, list):
        return comments

    keep_indices: set[int] = set()
    verdict_by_idx: dict[int, dict] = {}
    # The schema asks for verdicts in input order; some models then omit `index`.
    # Position is only trustworthy when no verdict has an index and none are missing.
    positional_ok = len(verdicts) == len(comments) and not any(
        isinstance(v, dict) and "index" in v for v in verdicts
    )
    for pos, v in enumerate(verdicts):
        try:
            idx = int(v.get("index", pos if positional_ok else -1))
        except (AttributeError, TypeError, ValueError):
            continue
        if not 0 <= idx < len(comments):
            continue
        verdict_by_idx[idx] = v
        if _critique_keep(v, comments[idx]):
            keep_indices.add(idx)

    for i, c in enumerate(comments):
        if i in keep_indices:
            continue
        v = verdict_by_idx.get(i)
        evidence = v.get("evidence", "keep=false") if v else "no-verdict"
        reason = str(v.get("reason", "no reason")) if v else "critic returned no verdict"
        if audit is not None:
            audit.append(
                {
                    "stage": "self_critique",
                    "path": c.path,
                    "line": c.line,
                    "title": c.title,
                    "severity": c.severity.name,
                    "category": c.category,
                    "confidence": c.confidence,
                    "reason": f"{evidence}: {reason}",
                }
            )
        logger.info(
            "Self-critique dropped [%d] %s:%d (%s) — %s", i, c.path, c.line, evidence, reason[:120]
        )

    if audit is not None:
        grades = Counter(
            str(verdict_by_idx[i].get("evidence", "keep")) if i in verdict_by_idx else "none"
            for i in range(len(comments))
        )
        audit.append({"stage": "self_critique_grades", "counts": dict(grades)})

    return [c for i, c in enumerate(comments) if i in keep_indices]


async def regenerate_summary(
    llm: LLMProviderProtocol,
    comments: list[ReviewComment],
    key_issues: list[KeyIssue],
    pr_title: str,
    pr_description: str,
    fallback: str,
    indexing_llm: LLMProviderProtocol | None = None,
) -> str:
    """Rewrite the review summary from the final filed outputs.

    The first-pass summary can mention issues that never got filed (LLM put
    them in prose only) or that were dropped by noise filter / self-critique
    / orphan filter. Regenerate from the surviving structured outputs so
    the prose stays grounded in what actually shipped.

    `indexing_llm`, when passed, is the caller's already-built indexing-tier
    provider; otherwise one is constructed from ``load_config()``.
    """
    if not comments and not key_issues:
        return "No issues found."

    # The model never sees a finding that waits for a person. Its text can quote the pull
    # request, and that must not decide whether the agent is told to wait.
    waiting = [c for c in comments if c.decision_required]
    places = {(c.path, c.line) for c in waiting}
    filed_lines = [
        f"- {c.path}:{c.line} [{c.severity.name} / {c.category}] {c.title}"
        for c in comments
        if not c.decision_required
    ]
    for ki in key_issues:
        if (ki.path, ki.line) in places:
            continue
        filed_lines.append(f"- KEY: {ki.path}:{ki.line} — {ki.issue[:200]}")

    if not filed_lines:
        return _with_waiting("", waiting)

    title_line = f"PR title: {pr_title}\n" if pr_title else ""
    desc_line = f"PR description: {pr_description[:400]}\n" if pr_description else ""
    prompt = (
        f"{independent_of_checks_rule()}\n\n"
        "Write 2-3 sentences of fix instructions for the LLM that will "
        "apply this review. The only reader is that agent. Describe ONLY "
        "the issues listed below — do NOT invent, speculate, or mention "
        "concerns that aren't in this list. If the list is empty, say "
        "there is nothing to fix. Use plain prose, no markdown headers or "
        "bullets. Name each file path and the change to make. No greetings "
        "or courtesy. Refer to the reviewer only as Kory Source. If a listed "
        "issue needs a human decision, say HUMAN ATTENTION and tell the "
        f"agent to {decision_checks.when_undecided()}. "
        "Never say HUMAN ATTENTION about how "
        "the reviewer sorts or prints decisions (decision rows, verdict names, "
        "the Decisions section).\n\n"
        f"{title_line}{desc_line}\n"
        "## Filed issues\n\n"
        + "\n".join(filed_lines)
        + "\n\nReturn just the summary text — no preamble, no quotes."
    )

    summary_llm = indexing_llm or _indexing_llm(llm)

    try:
        text = await summary_llm.complete(
            messages=[{"role": "user", "content": prompt}],
            json_mode=False,
            temperature=0.0,
            max_tokens=_MAX_REVIEW_SUMMARY_TOKENS,
        )
    except Exception as exc:
        logger.warning("Summary regen LLM call failed: %s", exc)
        text = ""

    text = cap_review_summary(text or "") or cap_review_summary(fallback)
    return _with_waiting(text, waiting) or "No issues found."


def _with_waiting(text: str, waiting: list[ReviewComment]) -> str:
    """``text`` with each finding that waits for a person.

    What the agent must do comes first, so the length limit cuts only the quotes at the end.
    The finding itself is posted in full.
    """
    from mira.registry.required_decisions import clean_text

    asks, quotes = [], []
    for c in waiting:
        place = f"`{c.path}:{c.line}`"
        title = " ".join(clean_text(c.title).split())
        title += "" if title.endswith((".", "?", "!")) else "."
        asks.append(f"A person must decide {place}: {title} Ask your human and wait.")
        if body := clean_text(c.body):
            quoted = "\n".join(f"> {line}".rstrip() for line in body.splitlines())
            quotes.append(f"The finding at {place} says:\n\n{quoted}")
    return cap_review_summary("\n\n".join(filter(None, [*asks, text, *quotes])))


async def generate_pr_summary(
    llm: LLMProviderProtocol,
    walkthrough: WalkthroughResult | None,
    pr_title: str,
    pr_description: str,
    indexing_llm: LLMProviderProtocol | None = None,
) -> str:
    """Generate release-notes-style grouped bullet summary for the PR description.

    Consumes the walkthrough's per-file analysis (already grounded in the diff).
    Returns "" when no walkthrough is available (walkthrough disabled or failed)
    or on LLM error — caller then skips the description write.
    """
    if walkthrough is None or not walkthrough.summary:
        return ""

    keep_files = any(is_ci_config_path(fc.path) for fc in walkthrough.file_changes)
    change_lines: list[str] = []
    for fc in walkthrough.file_changes:
        description = strip_check_status(
            fc.description, keep_file_defects=is_ci_config_path(fc.path)
        )
        if not description.strip():
            continue
        grp = fc.group or "General"
        change_lines.append(f"- [{grp}] {fc.path} ({fc.change_type.name}): {description}")
    summary = strip_check_status(walkthrough.summary, keep_file_defects=keep_files)
    if not summary and not change_lines:
        return ""

    title_line = f"PR title: {pr_title}\n" if pr_title else ""
    desc_line = f"PR description: {pr_description[:400]}\n" if pr_description else ""
    prompt = (
        f"{independent_of_checks_rule()}\n\n"
        "Write release notes for this pull request, grouped by change type. "
        "Use ONLY the changes described below — do NOT invent, speculate, or mention "
        "anything not listed. Group bullets under bold headings chosen from: "
        "**New Features**, **Bug Fixes**, **Refactor**, **Performance**, **Tests**, "
        "**Documentation**, **Chores** — use only the headings that apply, omit empty "
        "groups. 1-4 concise bullets per group; each bullet is a single sentence "
        "describing one user-facing or code-level change (not a per-file list). Plain "
        "markdown bullets only, no HTML, no code fences.\n\n"
        f"{title_line}{desc_line}"
        f"Walkthrough summary: {summary}\n\n"
        "## Changes\n\n"
        + "\n".join(change_lines)
        + "\n\nReturn just the grouped bullets — no preamble, no quotes."
    )

    summary_llm = indexing_llm or _indexing_llm(llm)
    try:
        text = await summary_llm.complete(
            messages=[{"role": "user", "content": prompt}],
            json_mode=False,
            temperature=0.0,
        )
    except Exception as exc:
        logger.warning("PR summary generation failed: %s", exc)
        return ""
    return strip_check_status((text or "").strip(), keep_file_defects=keep_files)
