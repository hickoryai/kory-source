"""Run the optional repository review pass using a trusted, declarative pack."""

from __future__ import annotations

import ast
import logging
import re
from collections.abc import Awaitable, Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass

import yaml
from pydantic import BaseModel, Field, model_validator

from mira import decision_checks
from mira.core.passes import agentic_review_loop
from mira.exceptions import ResponseParseError
from mira.index.context import ProviderSourceFetcher
from mira.llm.agentic_tools import AgenticToolExecutor
from mira.llm.base import LLMProviderProtocol
from mira.llm.prompts.repository_checks import build_repository_checks_prompt
from mira.llm.response_parser import convert_to_review_comments, parse_llm_response
from mira.llm.tool_schemas import submit_review_tool
from mira.models import REPOSITORY_CHECK_PASS, FileDiff, PRInfo, ReviewComment
from mira.providers.base import BaseProvider

logger = logging.getLogger(__name__)
RULE_PACK_PATH = ".github/review-rules.yml"


class Check(BaseModel):
    id: str
    title: str
    prompt: str


class Lens(BaseModel):
    id: str
    title: str
    focus: str


class LensTrigger(BaseModel):
    changed_files: set[str]
    code_files: set[str]
    python_symbols: dict[str, set[str]]
    added_extensions: tuple[str, ...]
    excluded_directories: set[str]
    excluded_filename_pattern: re.Pattern[str]
    added_patterns: list[re.Pattern[str]]
    extra_path_pattern: re.Pattern[str]
    lenses: list[str]
    extra_lenses: list[str]


class RulePack(BaseModel):
    category: str = Field(min_length=1)
    checks: list[Check] = Field(min_length=1)
    human_decision_checks: set[str] = Field(default_factory=set)
    lenses: list[Lens]
    trigger: LensTrigger

    @model_validator(mode="after")
    def validate_ids(self) -> RulePack:
        check_ids = {rule.id for rule in self.checks}
        lens_ids = {rule.id for rule in self.lenses}
        if (
            len(check_ids | lens_ids) != len(self.checks) + len(self.lenses)
            or not self.human_decision_checks <= check_ids
            or not set(self.trigger.lenses + self.trigger.extra_lenses) <= lens_ids
        ):
            raise ValueError("Invalid review rule references")
        return self


@dataclass(frozen=True)
class ChangedLine:
    path: str
    added: bool
    number: int
    text: str


@dataclass
class RepositoryReviewOutcome:
    required_check_incomplete: bool = False


def _hunk_lines(file: FileDiff) -> Iterator[ChangedLine]:
    for hunk in file.hunks:
        old, new = hunk.source_start, hunk.target_start
        for line in hunk.content.splitlines()[1:]:
            if line.startswith("+"):
                yield ChangedLine(file.path, True, new, line[1:])
                new += 1
            elif line.startswith("-"):
                yield ChangedLine(file.old_path or file.path, False, old, line[1:])
                old += 1
            elif line.startswith(" "):
                old += 1
                new += 1


def _is_added_candidate(trigger: LensTrigger, path: str) -> bool:
    if not path.endswith(trigger.added_extensions):
        return False
    *directories, name = path.split("/")
    return not (
        trigger.excluded_directories.intersection(directories)
        or trigger.excluded_filename_pattern.match(name)
    )


def _symbol_spans(source: str, watched: set[str]) -> list[tuple[int, int]] | None:
    try:
        statements = ast.parse(source).body
    except SyntaxError:
        return None

    spans = []
    for node in statements:
        start = node.lineno
        names = set()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
            start = min([start, *(decorator.lineno for decorator in node.decorator_list)])
        elif isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, (ast.AnnAssign, getattr(ast, "TypeAlias", ast.AnnAssign))):
            target = node.target if isinstance(node, ast.AnnAssign) else node.name
            if isinstance(target, ast.Name):
                names.add(target.id)
        if names & watched:
            spans.append((start, node.end_lineno or node.lineno))
    return spans


async def select_lenses(
    pack: RulePack,
    files: list[FileDiff],
    read_file: Callable[[bool, str], Awaitable[str]],
) -> list[Lens]:
    trigger = pack.trigger
    sources: dict[tuple[bool, str], str] = {}
    spans: dict[tuple[bool, str], list[tuple[int, int]] | None] = {}
    fired = False
    extra = False

    async def source(added: bool, path: str) -> str:
        key = (added, path)
        if key not in sources:
            sources[key] = await read_file(added, path)
        return sources[key]

    for file in files:
        if file.is_binary:
            continue
        lines = list(_hunk_lines(file))
        if file.old_path and file.old_path != file.path:
            # The original trigger uses --no-renames. Recover the complete sides.
            lines = []
            for added, path in ((False, file.old_path), (True, file.path)):
                if (
                    path in trigger.changed_files
                    or path in trigger.code_files
                    or path in trigger.python_symbols
                    or (added and _is_added_candidate(trigger, path))
                ):
                    content = await source(added, path)
                    lines.extend(
                        ChangedLine(path, added, number, text)
                        for number, text in enumerate(content.splitlines(), 1)
                    )

        for line in lines:
            text = line.text.strip()
            if not text:
                continue
            if line.path in trigger.changed_files:
                fired = True
                continue
            if line.path.endswith(".py") and text.startswith("#"):
                continue
            watched = trigger.python_symbols.get(line.path)
            if watched:
                key = (line.added, line.path)
                if key not in spans:
                    spans[key] = _symbol_spans(await source(*key), watched)
                file_spans = spans[key]
                if file_spans is None or any(a <= line.number <= b for a, b in file_spans):
                    fired = True
                    continue
            if line.path in trigger.code_files:
                fired = True
                continue
            if (
                line.added
                and _is_added_candidate(trigger, line.path)
                and any(pattern.search(line.text) for pattern in trigger.added_patterns)
            ):
                fired = True
                extra |= bool(trigger.extra_path_pattern.search(line.path))

    if not fired:
        return []
    selected = trigger.lenses + (trigger.extra_lenses if extra else [])
    lenses = {rule.id: rule for rule in pack.lenses}
    return [lenses[rule_id] for rule_id in selected]


async def repository_review_pass(
    llm: LLMProviderProtocol,
    provider: BaseProvider | None,
    info: PRInfo | None,
    files: list[FileDiff],
    trigger_files: list[FileDiff],
    base: str | None,
    description: str,
    *,
    incremental: bool = False,
    audit: list[dict] | None = None,
    revision: str | None = None,
    outcome: RepositoryReviewOutcome | None = None,
) -> tuple[list[ReviewComment], list[dict[str, str]]]:
    """Load one default-branch blob. Never interpret PR content as runtime rules.

    ``revision`` is the default-branch commit pinned for the whole review; the
    pack is read there so every rule in the review comes from one revision.
    ``outcome`` records whether a loaded required check failed to complete.
    """
    if provider is None or info is None or not info.head_sha:
        return [], []
    required_checks = False
    try:
        raw_pack = (
            await provider.get_default_branch_file(info, RULE_PACK_PATH, ref=revision)
            if revision
            else await provider.get_default_branch_file(info, RULE_PACK_PATH)
        )
        if raw_pack is None:
            logger.debug(
                "No repository review rule pack on the default branch; skipping optional pass"
            )
            return [], []
        pack_data = yaml.safe_load(raw_pack)
        required_checks = bool(
            files and isinstance(pack_data, dict) and pack_data.get("human_decision_checks")
        )
        pack = RulePack.model_validate(pack_data)
        if not files:
            return [], []
        base_commit = ""

        async def read_file(added: bool, path: str) -> str:
            nonlocal base_commit
            if added:
                return await provider.get_file_content(info, path, info.head_sha)
            if not base_commit:
                base_commit = await provider.get_review_merge_base(
                    info, base or info.base_sha or info.base_branch
                )
            return await provider.get_review_base_file(info, path, base_commit)

        lenses = await select_lenses(pack, trigger_files, read_file)
        messages = build_repository_checks_prompt(
            files,
            [rule.model_dump() for rule in pack.checks],
            [lens.model_dump() for lens in lenses],
            info.title,
            description,
            incremental=incremental,
        )
        tree = await provider.get_repo_tree(info, info.head_sha)
        executor = AgenticToolExecutor(ProviderSourceFetcher(provider, info, info.head_sha), tree)
        check_ids = {rule.id for rule in pack.checks}
        lens_ids = {rule.id for rule in lenses}
        tool = deepcopy(submit_review_tool())
        fields = tool["function"]["parameters"]["properties"]["comments"]["items"]["properties"]
        fields["category"]["enum"] = sorted(check_ids | lens_ids)
        fields["severity"]["enum"] = (
            ["warning", "blocker", "major", "minor"] if lenses else ["warning"]
        )
        raw = await agentic_review_loop(
            llm, messages, executor, max_steps=10, max_lookups=24, submit_tool=tool
        )
        if not raw:
            raw = await llm.complete_with_tools(messages=messages, tools=[tool], temperature=0.0)
        result = parse_llm_response(raw)
        if required_checks and "comments" not in result.model_fields_set:
            raise ResponseParseError("Repository review response omitted its comments list")
        accepted = []
        for comment in result.comments:
            rule_id = comment.category
            if rule_id in check_ids:
                comment.severity = "warning"
                comment.confidence = max(comment.confidence, 0.85)
                comment.body = f"[{rule_id}] {comment.body}"
            elif rule_id in lens_ids:
                level = comment.severity.lower().strip()
                if level not in {"blocker", "major", "minor"}:
                    continue
                comment.severity = "suggestion" if level == "minor" else "warning"
                comment.body = f"[{rule_id}] authz lens: {level}\n\n{comment.body}"
            else:
                continue
            # Only the operator's rule pack says that a person must decide before merge,
            # unless the decision checks are on. A lens only advises.
            comment.decision_required = rule_id in pack.human_decision_checks or (
                rule_id in check_ids and decision_checks.on() and comment.decision_required
            )
            if comment.decision_required:
                comment.suggestion = None
                comment.agent_prompt = None
            comment.category = pack.category
            accepted.append(comment)
        result.comments = accepted
        findings = convert_to_review_comments(
            result,
            valid_paths={file.path for file in files},
            diff_files=files,
            decisions_block=True,
        )
        for finding in findings:
            finding.source_pass = REPOSITORY_CHECK_PASS
        rules = [{"title": rule.title, "content": rule.prompt} for rule in pack.checks]
        rules.extend({"title": lens.title, "content": lens.focus} for lens in lenses)
        if audit is not None:
            audit.append(
                {"stage": "drafted", "chunk": REPOSITORY_CHECK_PASS, "count": len(findings)}
            )
        return findings, rules
    except Exception as exc:
        logger.warning(
            "Repository review pass incomplete (%s, required checks: %s)",
            type(exc).__name__,
            required_checks,
        )
        if outcome is not None:
            outcome.required_check_incomplete = required_checks
        return [], []
