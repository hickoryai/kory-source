#!/usr/bin/env python3
"""Reject hard-coded, versioned model ids used as a selection.

A default, fallback or automated choice must name a stable selector (a family,
optionally scoped by provider or account), or read an explicit version at run
time. A concrete version in source goes stale and keeps being served.

What is checked, by file type:

- Python: every string value, including ones assembled from constants in the
  same file. Docstrings and comments are prose.
- Other code (JS, TS, Rust, Terraform, ...): every string literal.
- Config, shell and anything else: every line without its comments, with
  ``${VAR:-default}`` read as its default.
- Markdown: only assignments to a selection key, and shell defaults, inside
  fenced blocks. Prose, and a version typed into a command, are allowed.

What is allowed:

- the paths in ``EXEMPT_PATHS`` (catalog metadata, tests, fixtures, history);
- a recorded result such as ``actual_model`` in JSON, YAML or Markdown;
- one line, or one Markdown fence, marked ``model-version-ok: <reason>`` on it
  or on the line above it.

This is a regression guard on literals. It does not follow values between files.
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

EXEMPT_PATHS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^src/mira/llm/models\.json$",  # catalog: concrete ids, limits and prices
        r"^CHANGELOG\.md$",  # record of past releases
        r"(^|/)(uv\.lock|package-lock\.json)$",
        r"(^|/)(tests|__tests__|fixtures)/",
        r"(^|/)test_[^/]+\.py$",
        r"\.(test|spec)\.[cm]?[jt]sx?$",
    )
)

MARKER = re.compile(r"model-version-ok:[ \t]*(.*?)[ \t]*(?:-->|\*/|$)")
MIN_REASON = 10

_START = r"(?<![A-Za-z0-9_])"
_BODY = r"(?P<rest>(?:[-:@]|v?\d)[A-Za-z0-9._:@-]*)"
_FAMILY = re.compile(
    _START
    + r"(?P<family>claude|chatgpt|gpt|gemini|gemma|grok|sonnet|opus|haiku|fable"
    + r"|sol|luna|terra|astra|llama|codellama|mistral|mixtral|ministral|magistral"
    + r"|codestral|devstral|pixtral|deepseek|qwen|qwq|kimi|moonshot|glm|minimax"
    + r"|jamba|ernie|command-(?:r|a|light)|nova(?:-(?:micro|lite|pro|premier|sonic))?"
    + r"|titan-(?:text|embed)|phi|text-embedding|voyage)"
    + _BODY,
    re.IGNORECASE,
)
# o3-mini, or a bare o3 behind a provider; a bare "o3" alone is too ambiguous.
_O_SERIES = re.compile(
    _START
    + r"(?:o[1-9]-(?:mini|pro|preview|deep-research|\d{4})[\w.-]*"
    + r"|(?<=[A-Za-z0-9]/)o[1-9](?![\w.-]))",
    re.IGNORECASE,
)
# Any Bedrock vendor, including families not listed above.
_BEDROCK = re.compile(
    _START + r"(?:amazon|anthropic|ai21|cohere|deepseek|meta|mistral|openai|qwen|stability|writer)"
    r"\.[A-Za-z0-9.-]+-v\d+(?::\d+)?",
    re.IGNORECASE,
)
# Tiers, not providers: what follows @ is a dated version, never an account.
_TIERS = frozenset({"sonnet", "opus", "haiku", "fable"})
# Programs named after a family. Their numbers are program versions.
_PROGRAM = re.compile(
    r"^-(?:(?:cli|agent|sdk|acp|desktop|action|plugin|linux|darwin|win\d*)(?![A-Za-z0-9])"
    r"|code(?!-fast)(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
# 70b, 8x7b, a3b, 128k and 1m are sizes, not versions.
_SIZE = re.compile(r"^[ae]?\d+(?:x\d+)?[bkm]$", re.IGNORECASE)

_RECORD = r"(?:actual|served|reported|response)(?:_model|Model)s?|actual"
_RECORDED = re.compile(
    rf"""(?:^|[\s{{,"'])(?:{_RECORD})["']?\s*:\s*(?:["']|\[[^\]]*)?$""",
)
_SELECTION = re.compile(
    r"""(?ix)
    ["']?[\w.-]*(?:model|candidate|selector|fallback|default)[\w.-]*["']?
    \s*(?::\s*[\w\[\], |.]+\s*=|[:=])\s*(?:["'\s]*|\[[^\]]*)$
    """
)
_LIST_KEY = re.compile(r"^\s*(?:-\s+)?[\w.-]+:\s*$")
_LIST_ITEM = re.compile(r"^\s*-\s+[\"']?$")
_SHELL_DEFAULT = re.compile(r"\$\{\w+:?[-=]([^${}]*)\}")
_CONSTANT = re.compile(
    r"""(?mx)
    ^[ \t]*(?:(?:export|pub|const|let|var|static|readonly|local)[ \t]+)*
    ([A-Za-z_]\w*)[ \t]*(?::[^=\n]+)?=[ \t]*(["']?)([\w.:@/-]+)\2[ \t]*;?[ \t]*$
    """
)
_FENCE = re.compile(r"^[ \t>]*(`{3,}|~{3,})")

_SLASH_COMMENT = r"//[^\n]*|/\*.*?\*/"
_DOUBLE = r'"(?:\\.|[^"\\])*"'
_SINGLE = r"'(?:\\.|[^'\\\n])*'"
_TEMPLATE = r"`(?:\\.|[^`\\])*`"
_JS = re.compile(rf"(?s)(?P<c>{_SLASH_COMMENT})|{_DOUBLE}|{_SINGLE}|{_TEMPLATE}")
# A lone ' is a Rust lifetime, so only double quotes open a string.
_C_LIKE = re.compile(rf"(?s)(?P<c>{_SLASH_COMMENT})|{_DOUBLE}|{_TEMPLATE}")
_HCL = re.compile(
    rf"(?s)(?P<c>{_SLASH_COMMENT}|\#[^\n]*)|{_DOUBLE}"
    r"|<<[-~]?(?P<tag>\w+)\n.*?\n[ \t]*(?P=tag)(?!\w)"
)
_LEXERS = {
    **dict.fromkeys((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"), _JS),
    **dict.fromkeys((".rs", ".go", ".java", ".kt", ".cs", ".swift"), _C_LIKE),
    **dict.fromkeys((".tf", ".tfvars", ".hcl"), _HCL),
}
_HASH_LINE = re.compile(r"""("(?:\\.|[^"\\\n])*"|'[^'\n]*')|(?:(?<=\s)|^)\#[^\n]*""", re.MULTILINE)
_NO_COMMENTS = frozenset({".json", ".jsonl"})
_RECORD_FILES = frozenset({".json", ".jsonl", ".yaml", ".yml"})


class Finding(NamedTuple):
    path: str
    line: int
    detail: str


def _versioned(rest: str) -> bool:
    if _PROGRAM.match(rest):
        return False
    return any(
        any(c.isdigit() for c in token) and not _SIZE.match(token)
        for token in re.split(r"[-._:@]", rest)
    )


def model_ids(text: str) -> Iterator[tuple[int, str]]:
    """Yield the offset and text of each versioned model id."""
    seen: set[int] = set()
    for pattern in (_FAMILY, _O_SERIES, _BEDROCK):
        for match in pattern.finditer(text):
            end = match.end()
            if pattern is _FAMILY:
                rest = match["rest"]
                account = rest.startswith("@") and match["family"].lower() not in _TIERS
                if account or text[end : end + 1] == "/":
                    # provider@account scopes an id; the account is not a version.
                    rest = rest.split("@", 1)[0]
                if not _versioned(rest):
                    continue
            start = match.start()
            while start and re.match(r"[\w.@/:-]", text[start - 1]):
                start -= 1
            if start not in seen:
                seen.add(start)
                yield start, text[start:end].rstrip(".:-@")


def _line(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _blank(text: str) -> str:
    return re.sub(r"[^\n]", " ", text)


def _expand(text: str) -> str:
    """Read shell defaults and same-file constants as the text they stand for."""
    values: dict[str, set[str]] = {}
    for match in _CONSTANT.finditer(text):
        values.setdefault(match[1], set()).add(match[3])

    def constant(match: re.Match[str]) -> str:
        known = values.get(match[1] or match[2], set())
        return next(iter(known)) if len(known) == 1 else match[0]

    # Defaults nest: ${A:-${B:-value}}.
    for _ in range(5):
        text, count = _SHELL_DEFAULT.subn(r"\1", text)
        if not count:
            break
    text = re.sub(r"\$\{(?:local\.)?(\w+)\}|\$([A-Za-z_]\w*)", constant, text)
    return re.sub(r"""(["'`])[ \t]*\+[ \t]*\1""", "", text)


def _scan_python(text: str) -> Iterator[tuple[int, str]]:
    tree = ast.parse(text)
    assigned: dict[str, set[str | None]] = {}
    prose: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            prose.add(id(node.value))
        targets = node.targets if isinstance(node, ast.Assign) else []
        if isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                value = node.value
                known = value.value if isinstance(value, ast.Constant) else None
                assigned.setdefault(target.id, set()).add(known if isinstance(known, str) else None)

    def value_of(node: ast.AST) -> str:
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else "\0"
        if isinstance(node, ast.Name):
            known = assigned.get(node.id, set())
            return (next(iter(known)) if len(known) == 1 else None) or "\0"
        if isinstance(node, ast.FormattedValue):
            return value_of(node.value)
        if isinstance(node, ast.JoinedStr):
            return "".join(value_of(part) for part in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return value_of(node.left) + value_of(node.right)
        return "\0"

    def visit(node: ast.AST) -> Iterator[tuple[int, str]]:
        if id(node) in prose:
            return
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            value = value_of(node)
            found = list(model_ids(value))
            for offset, model in found:
                line = node.lineno + value.count("\n", 0, offset)
                yield min(line, node.end_lineno or line), model
            if found:
                return
        for child in ast.iter_child_nodes(node):
            yield from visit(child)

    yield from visit(tree)


def _scan_code(text: str, lexer: re.Pattern[str]) -> Iterator[tuple[int, str]]:
    text = _expand(text)
    for match in lexer.finditer(text):
        if match["c"] is None:
            for offset, model in model_ids(match[0]):
                yield _line(text, match.start() + offset), model


def _scan_plain(text: str, suffix: str) -> Iterator[tuple[int, str]]:
    if suffix not in _NO_COMMENTS:
        text = _HASH_LINE.sub(lambda m: m[0] if m[1] else _blank(m[0]), text)
    text = _expand(text)
    for offset, model in model_ids(text):
        if suffix in _RECORD_FILES and _RECORDED.search(text[max(0, offset - 300) : offset]):
            continue
        yield _line(text, offset), model


def _scan_markdown(text: str) -> Iterator[tuple[int, str]]:
    fence = list_key = ""
    for number, raw in enumerate(text.splitlines(), 1):
        opened = _FENCE.match(raw)
        if opened and (not fence or opened[1].startswith(fence)):
            fence = "" if fence else opened[1]
            list_key = ""
            continue
        if not fence:
            continue
        if _LIST_KEY.match(raw):
            list_key = raw
        elif not re.match(r"^\s*(?:-\s|#|$)", raw):
            list_key = ""
        expanded = _expand(raw)
        shell_default = _SHELL_DEFAULT.search(raw)
        for offset, model in model_ids(expanded):
            before, after = expanded[:offset], expanded[offset + len(model) :]
            if _LIST_ITEM.match(before):
                before = list_key  # a YAML item is selected by the key above it
            if _RECORDED.search(before):
                continue
            # MODEL=x command ... is one explicit run, not a stored default.
            one_run = re.match(r"^[\s$]*(?:\w+=\S*\s+)*\w+=[\"']?$", before) and re.match(
                r"[\"']?[ \t]+[\w./]", after
            )
            command_flag = re.search(r"(?:^|\s)--?[\w-]+[= ][\"']?$", before)
            if shell_default or (_SELECTION.search(before) and not one_run and not command_flag):
                yield number, model


def _marked_lines(text: str) -> tuple[set[int], list[int]]:
    """Lines covered by a documented exception, and markers without a reason."""
    lines = text.splitlines()
    covered: set[int] = set()
    unexplained: list[int] = []
    for index, line in enumerate(lines):
        marker = MARKER.search(line)
        if not marker:
            continue
        if len(marker[1]) < MIN_REASON:
            unexplained.append(index + 1)
            continue
        covered.add(index + 1)
        if not re.match(r"^\s*(?:#|//|/\*|<!--|--)", line):
            continue  # trailing comment: this line only
        covered.add(index + 2)
        fence = _FENCE.match(lines[index + 1]) if index + 1 < len(lines) else None
        if fence:
            for inner in range(index + 2, len(lines)):
                covered.add(inner + 1)
                closed = _FENCE.match(lines[inner])
                if closed and closed[1].startswith(fence[1]):
                    break
    return covered, unexplained


def _scan(suffix: str, text: str) -> Iterator[tuple[int, str]]:
    if suffix in {".py", ".pyi"}:
        return _scan_python(text)
    if suffix in _LEXERS:
        return _scan_code(text, _LEXERS[suffix])
    if suffix in {".md", ".mdx"}:
        return _scan_markdown(text)
    return _scan_plain(text, suffix)


def scan_text(path: str, text: str) -> list[Finding]:
    """Findings for one file, named by its path from the repository root."""
    if any(pattern.search(path) for pattern in EXEMPT_PATHS):
        return []
    suffix = Path(path).suffix.lower()
    try:
        hits = set(_scan(suffix, text))
    except (SyntaxError, ValueError):  # not Python this interpreter can parse
        hits = set(_scan_plain(text, suffix))
    covered, unexplained = _marked_lines(text)
    findings = [
        Finding(path, line, f"versioned model id {model!r}")
        for line, model in hits
        if line not in covered
    ]
    findings += [Finding(path, line, "model-version-ok needs a reason") for line in unexplained]
    return sorted(findings)


def main(argv: list[str] | None = None) -> int:
    findings: list[Finding] = []
    for name in sys.argv[1:] if argv is None else argv:
        path = Path(name)
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # binary
        findings += scan_text(path.as_posix().removeprefix("./"), text)
    for finding in findings:
        print(f"{finding.path}:{finding.line}: {finding.detail}")
    if findings:
        print(
            "\nUse a stable model name, or read the version from explicit runtime input.\n"
            "For genuine wire metadata, add a comment: model-version-ok: <reason>.\n"
            "See CONTRIBUTING.md, 'Model names'."
        )
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
