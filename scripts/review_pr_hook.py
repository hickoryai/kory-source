#!/usr/bin/env python3
"""PreToolUse hook: run the shared review-pr author self-review gate.

The gate lives in the review-pr skill pack, not in this repository. This
shim looks for the pack in this order and runs the first ``hooks/entry.py``
it finds with the same hook payload:

1. the checkout's ``.agents/skills/review-pr``
2. ``$KORY_SKILLS_DIR/review-pr`` when ``KORY_SKILLS_DIR`` is set
3. ``~/.agents/skills/review-pr``
4. legacy fallback: the checkout's ``.claude/skills/review-pr``, then
   ``~/.claude/skills/review-pr``

On a ticket branch the pack refuses ``git push`` without a passing author
record for the pushed commit, and ``gh pr create`` whose description does
not carry that recorded section. Other branches are not gated.

When the pack is missing, crashes, or hangs, this shim refuses a publish
command (``git push``, ``git send-pack``, ``gh pr create``) whose target
checkout is on a ticket branch, names a ticket branch, or cannot be read.
Inline code it cannot inspect (``bash -c``, ``python3 -c``, command
substitution, an unparseable command) is checked against the session
checkout the same way. Every other command is allowed.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PACK_LINK = "~/.agents/skills/review-pr"
LEGACY_PACK_LINK = "~/.claude/skills/review-pr"
TICKET_BRANCH_RE = re.compile(r"(?<![A-Za-z])HAI-\d+-", re.IGNORECASE)
# The hooks are killed at 30s. A hung pack plus the branch lookups below
# must still leave time to print the refusal.
TIMEOUT_SECONDS = 15
BRANCH_TIMEOUT_SECONDS = 3

_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "|&", "(", ")", "((", "))", "\n"})
_WRAPPERS = frozenset(
    {"sudo", "command", "builtin", "nohup", "env", "exec", "time", "nice", "then", "do", "else"}
)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_INLINE_FLAGS = {"python": "-c", "node": "-e", "perl": "-e", "ruby": "-e", "deno": "eval"}
_GIT_VALUE_OPTS = frozenset(
    {"-c", "--config-env", "--namespace", "--exec-path", "--super-prefix", "--attr-source"}
)
_GIT_PUBLISH = frozenset({"push", "send-pack"})
_GH_VALUE_OPTS = frozenset({"-R", "--repo", "--hostname"})


@dataclass
class Target:
    """One publish command and the checkout it runs against."""

    verb: str
    directory: str
    git_dir: str | None = None
    refs: list[str] = field(default_factory=list)


def pack_roots() -> list[Path]:
    roots = [REPO_ROOT / ".agents/skills/review-pr"]
    skills_dir = os.environ.get("KORY_SKILLS_DIR", "").strip()
    if skills_dir:
        roots.append(Path(skills_dir).expanduser() / "review-pr")
    roots.append(Path(PACK_LINK).expanduser())
    roots += [REPO_ROOT / ".claude/skills/review-pr", Path(LEGACY_PACK_LINK).expanduser()]
    return roots


def pack_entry() -> Path | None:
    for root in pack_roots():
        entry = root / "hooks" / "entry.py"
        if entry.is_file():
            return entry
    return None


def _tokens(command: str) -> list[str] | None:
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return None


def _segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in _SEPARATORS or set(token) <= set(";&|()"):
            segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _place(base: str, value: str) -> str:
    path = os.path.expanduser(value)
    return path if os.path.isabs(path) else os.path.normpath(os.path.join(base, path))


def _program(word: str) -> str:
    return word.rsplit("/", 1)[-1].lower()


def _inline_language(name: str) -> str | None:
    for language in _INLINE_FLAGS:
        if (
            name == language
            or name.startswith(language)
            and name[len(language) :].replace(".", "").isdigit()
        ):
            return language
    return None


def _git_target(words: list[str], index: int, directory: str, git_dir: str | None) -> Target | None:
    while index < len(words):
        word = words[index]
        name, _, inline = word.partition("=")
        if word == "-C" or (word.startswith("-C") and not word.startswith("--")):
            value = words[index + 1] if word == "-C" and index + 1 < len(words) else word[2:]
            directory = _place(directory, value)
            index += 2 if word == "-C" else 1
        elif name in {"--git-dir", "--work-tree"}:
            value = inline if "=" in word else (words[index + 1] if index + 1 < len(words) else "")
            if name == "--git-dir":
                git_dir = _place(directory, value)
            else:
                directory = _place(directory, value)
            index += 1 if "=" in word else 2
        elif name in _GIT_VALUE_OPTS:
            index += 1 if "=" in word else 2
        elif word.startswith("-"):
            index += 1
        else:
            if word.lower() not in _GIT_PUBLISH:
                return None
            refs = [arg for arg in words[index + 1 :] if not arg.startswith("-")]
            return Target("git push", directory, git_dir, refs)
    return None


def _gh_target(words: list[str], index: int, directory: str) -> Target | None:
    positional: list[str] = []
    refs: list[str] = []
    while index < len(words):
        word = words[index]
        name, _, inline = word.partition("=")
        if name in {"--head", "-H"}:
            value = inline if "=" in word else (words[index + 1] if index + 1 < len(words) else "")
            refs.append(value)
            index += 1 if "=" in word else 2
        elif name in _GH_VALUE_OPTS:
            index += 1 if "=" in word else 2
        elif word.startswith("-"):
            index += 1
        else:
            positional.append(word.lower())
            index += 1
    if positional[:2] == ["pr", "create"]:
        return Target("gh pr create", directory, None, refs)
    return None


def publish_targets(command: str, cwd: str, depth: int = 0) -> list[Target]:
    """Every publish command in ``command`` and the checkout it targets.

    Code this parser cannot see into becomes a target at the session
    checkout, so the fallback still refuses it there.
    """
    opaque = [Target("git push", cwd)]
    if depth > 3 or "`" in command or "$(" in command or "<(" in command:
        return opaque
    tokens = _tokens(command)
    if tokens is None:
        return opaque
    directory = cwd
    found: list[Target] = []
    for words in _segments(tokens):
        index = 0
        git_dir = None
        while index < len(words):
            word = words[index]
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word):
                key, value = word.split("=", 1)
                if key == "GIT_DIR":
                    git_dir = _place(directory, value)
                elif key == "GIT_WORK_TREE":
                    directory = _place(directory, value)
                index += 1
            elif word in _WRAPPERS or (
                index > 0 and word.startswith("-") and words[0] in _WRAPPERS
            ):
                index += 1
            else:
                break
        if index >= len(words):
            continue
        program = _program(words[index])
        rest = words[index + 1 :]
        if program == "cd":
            directory = _place(directory, rest[0]) if rest else os.path.expanduser("~")
        elif program == "git":
            target = _git_target(words, index + 1, directory, git_dir)
            if target is not None:
                found.append(target)
        elif program == "gh":
            target = _gh_target(words, index + 1, directory)
            if target is not None:
                found.append(target)
        elif program == "eval" or program == "xargs":
            found.extend(opaque)
        elif program in _SHELLS:
            flags = [
                arg
                for arg in rest
                if arg.startswith("-") and "c" in arg[1:] and not arg.startswith("--")
            ]
            if flags:
                position = rest.index(flags[0]) + 1
                inline = rest[position] if position < len(rest) else ""
                found.extend(publish_targets(inline, directory, depth + 1))
        else:
            language = _inline_language(program)
            if language is not None and _INLINE_FLAGS[language] in rest:
                found.append(Target("git push", directory))
    return found


def _branch(target: Target) -> str | None:
    argv = ["git", "-C", target.directory]
    if target.git_dir is not None:
        argv += ["--git-dir", target.git_dir]
    try:
        result = subprocess.run(
            [*argv, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=BRANCH_TIMEOUT_SECONDS,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _refusal(target: Target) -> str | None:
    if any(TICKET_BRANCH_RE.search(ref) for ref in target.refs):
        return "names a ticket branch"
    branch = _branch(target)
    if branch is None:
        return f"targets {target.directory}, whose branch cannot be read"
    if TICKET_BRANCH_RE.search(branch):
        return f"runs on ticket branch `{branch}`"
    return None


def fail_closed(payload: object, problem: str) -> int:
    """Refuse a ticket-branch publish when the pack cannot run."""
    if not isinstance(payload, dict):
        return 0
    params = payload.get("tool_input") or payload.get("toolInput") or payload.get("params") or {}
    command = params.get("command") if isinstance(params, dict) else None
    if not isinstance(command, str):
        return 0
    cwd = payload.get("cwd")
    base = cwd if isinstance(cwd, str) and cwd else os.getcwd()
    for target in publish_targets(command, base):
        reason = _refusal(target)
        if reason is None:
            continue
        message = (
            f"BLOCKED by review-pr: refusing `{target.verb}`, which {reason}. {problem} "
            f"Install the review-pr skill pack at {PACK_LINK} (Kory Code code-install publishes it there)."
        )
        print(message, file=sys.stderr)
        print(json.dumps({"decision": "deny", "reason": message}))
        return 2
    return 0


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    entry = pack_entry()
    if entry is None:
        return fail_closed(payload, "The review-pr pack is not installed.")
    try:
        result = subprocess.run(
            [sys.executable, str(entry)],
            input=raw,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return fail_closed(
            payload, f"The review-pr pack at {entry} did not finish ({type(exc).__name__})."
        )
    if result.returncode not in (0, 2):
        detail = result.stderr.strip().splitlines()[-1:] or [f"exit {result.returncode}"]
        return fail_closed(payload, f"The review-pr pack at {entry} failed: {detail[0]}")
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
