"""Find the files a shell command removes or writes.

This reads common commands. It is not a shell: a program that writes files by
itself (an interpreter script, ``git apply``, a build) is not seen here.
"""

from __future__ import annotations

import os
import re
from collections import deque
from collections.abc import Callable
from copy import copy
from typing import NamedTuple

# Stands for text only the shell knows, such as an unset variable's value.
UNKNOWN = "\ufffc"
_EVAL_FORK_LIMIT = 128
_DYNAMIC_TEXT = re.compile(r"[$`~]")
_LITERAL_CD = (
    r"[ \t]*cd[ \t]+(?:(?:-L|-P)[ \t]+)?"
    r"""(?:[-./A-Za-z0-9_]+|'[^'\r\n]+'|"[^"$\\`!\r\n]+")[ \t]*"""
)
_LITERAL_CD_SCRIPT = re.compile(rf"{_LITERAL_CD}(?:[;\n]{_LITERAL_CD})*(?:[;\n][ \t]*)?")
_ASSIGN = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "!", "{", "}", "time"}
# A pipe before or after one of these is for every command up to its end.
_BLOCKS = {
    "if": "fi",
    "case": "esac",
    "{": "}",
    **dict.fromkeys(("for", "while", "until", "select"), "done"),
}
_OPENS, _CLOSES = set(_BLOCKS), set(_BLOCKS.values())
_WRAPPERS = {"sudo", "env", "command", "nohup", "nice", "timeout", "exec", "builtin", "xargs"}
_WRAPPER_VALUES = {
    "sudo": {"-u", "-g"},
    "env": {"-u", "--unset"},
    "nice": {"-n"},
    "timeout": {"-s", "-k"},
    "xargs": {"-I", "-n", "-P", "-L", "-d"},
}
# The wrappers that run a command in the shell itself, with the options that keep it so. Any other
# option, such as the -v of ``command -v cd``, only looks the name up or fails.
_IN_SHELL = {"command": re.compile(r"-p+|--"), "builtin": re.compile(r"--")}
_MOVES = {"cd", "pushd", "popd"}
# The folder ``env`` runs its command in: -CDIR, -C DIR, --chdir=DIR or --chdir DIR. GNU takes
# the start of a long name too.
_ENV_FOLDER = re.compile(r"-[iv0]*C(?P<short>.*)|--c(?:h(?:d(?:ir?)?)?)?(?P<long>=.*)?", re.S)
# The text ``env`` splits into words: -STEXT, -S TEXT, --split-string=TEXT or --split-string TEXT.
_ENV_SPLIT = re.compile(
    r"-[iv0]*S(?P<short>.*)|--s(?:p(?:l(?:i(?:t(?:-(?:s(?:t(?:r(?:i(?:ng?)?)?)?)?)?)?)?)?)?)?"
    r"(?P<long>=.*)?",
    re.S,
)
_ENV_ESCAPES = {"f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
INTERPRETER = re.compile(r"(?:python|pypy|node|deno|bun|ruby|perl|php|uv)[\d.]*")
_REMOVERS = {"rm", "rmdir", "unlink", "shred", "trash"}
# A mode such as -r or -022, also after options in one word. ``_plain`` drops it as an option.
_DASH_MODE = re.compile(r"-[RcfvhHLP]*[rwxXstugoa,+=0-7]")
# ``chmod -R``, also in a group such as -vR. After a mode letter, as in -rR, it is no option.
_RECURSIVE = re.compile(r"-[cfvhHLP]*R.*|--rec(?:u(?:r(?:s(?:i(?:ve?)?)?)?)?)?", re.S)
_REFERENCE = re.compile(r"--ref(?:e(?:r(?:e(?:n(?:ce?)?)?)?)?)?(=.*)?", re.S)
_COPIERS = {"cp", "install", "ln", "rsync"}
_ROOT_COMMAND = "git rev-parse --show-toplevel"


class Unreadable(Exception):
    """A text cannot be read before the shell runs the command."""


class EvalDirectoryLimit(Exception):
    """Too many possible directory changes for the shared guard to check."""


class _EvalBudget:
    """Limit the total work spent forking directory readings in one analysis."""

    def __init__(self) -> None:
        self.remaining = _EVAL_FORK_LIMIT
        self.children: dict[tuple[str, str, frozenset[tuple[str, str]], int, bool], list[Step]] = {}

    def fork(self) -> None:
        if self.remaining == 0:
            raise EvalDirectoryLimit
        self.remaining -= 1


class Command:
    def __init__(self) -> None:
        self.words: list[str] = []
        self.writes: list[tuple[str, str]] = []  # (mode, path) of each output redirect
        self.redirected = False  # Includes descriptor redirects without file targets.
        self.output: list[str] = []  # The one of them that takes standard output, if any.
        self.onto_file: dict[str, str] = {}  # Its descriptors that write to a file.
        self.stdin = ""
        self.typed = ""  # The operator that last set its standard input.
        self.mixed = False  # ``stdin`` is the text of another redirect than that one.
        self.assigns = False  # It sets a variable, for itself or for what follows.
        # The operators around it, the subshells it is in, and the one before the innermost.
        self.before = self.after = self.outer = ""
        self.group: tuple[int, ...] = ()
        self.in_block = False  # In an if, a loop, a case, a function or braces.
        self.depth = 0  # How many such blocks the operator before it is in.
        self.sure = True  # It runs whatever the commands before it return.
        self.background = False  # Its enclosing command list runs asynchronously.
        self.in_pipeline = False  # Syntactic membership, even if stdin is redirected.
        self.source: object | None = None  # The pipe it reads, and the one it writes to.
        self.pipe: object | None = None
        self.opened: dict[str, str] = {}  # Its descriptors that read, each with its file.
        self.input = ""  # The file that its standard input reads, if any.
        self.inputs: list[str] = []  # Each redirect that can change what it reads, as written.
        self.fed: Command | None = None  # Holds the input redirect of its group.
        self.onto: Command | None = None  # Holds the output redirects of its group.
        self.conditional: list[_Conditional] = []
        self.compound_ends: list[_CompoundEnd] = []
        self.negated = False
        self.subshells: list[tuple[int, ...]] = []  # Real subshells opening here.


class _Conditional(NamedTuple):
    operator: str
    owner: tuple[int, ...]
    length: int
    branch: object | None = None
    negated: bool = False


class _Operand(NamedTuple):
    operator: str
    start: int
    branch: object | None = None


class _Loop(NamedTuple):
    kind: str
    branch: object
    start: int
    count: int | None = None


class _CompoundEnd(NamedTuple):
    group: tuple[int, ...]
    subshell: bool
    negated: bool
    branch: object | None = None
    loop: _Loop | None = None
    redirected: bool = False


class _ShellPart(NamedTuple):
    end: str
    first: int
    concurrent_first: int
    source: object | None
    in_pipeline: bool
    list_start: int
    negated: bool


class _Reader:
    def __init__(
        self,
        text: str,
        names: dict[str, str],
        temp_output: Callable[[str, list[Command]], str] | None,
    ):
        self.text, self.names, self.at = text, names, 0
        self.temp_output = temp_output
        self.done: list[Command] = []
        self.now = Command()
        self.command_start = 0  # Includes substitutions parsed before the command ends.
        self.heredocs: list[tuple[str, Command, bool]] = []
        self.group: tuple[int, ...] = ()
        self.groups = self.blocks = 0
        self.number = ""  # Written before a redirect, as the 2 of ``2>file``.
        self.parts: list[_ShellPart] = []
        self.source: object | None = None
        self.first = 0  # Where this part of a pipeline starts in ``done``.
        self.concurrent_first = 0  # Also includes first-command substitutions in a group.
        self.in_pipeline = False
        self.list_start = 0  # Where this and-or list starts in ``done``.
        self.closed = False  # It is a whole group, so what follows are its redirects.
        self.skips = False  # This pipeline is after ``&&`` or ``||``, so it may not run.
        self.around: list[bool] = []  # The same for each subshell around it.
        self.operands: dict[tuple[tuple[int, ...], int], _Operand] = {}
        self.bodies: dict[tuple[tuple[int, ...], int], _Operand] = {}
        self.if_blocks: dict[tuple[tuple[int, ...], int], object] = {}
        self.elif_blocks: dict[tuple[tuple[int, ...], int], _Operand] = {}
        self.loop_blocks: dict[tuple[tuple[int, ...], int], _Loop] = {}

    def open(self, end: str, concurrent_first: int, negated: bool) -> None:
        self.parts.append(
            _ShellPart(
                end,
                len(self.done),
                concurrent_first,
                self.source,
                self.in_pipeline,
                self.list_start,
                negated,
            )
        )
        self.list_start = concurrent_first
        self.closed = False

    def close(
        self,
        end: str,
        command: Command,
        branch: object | None = None,
        loop: _Loop | None = None,
        redirected: bool = False,
    ) -> None:
        if self.parts and self.parts[-1].end == end:
            part = self.parts.pop()
            if end == ")" and part.concurrent_first < len(self.done):
                self.done[part.concurrent_first].subshells.append(self.group)
                self.done[-1].compound_ends.append(_CompoundEnd(self.group, True, part.negated))
            elif end in ("}", "fi", "done"):
                command.compound_ends.append(
                    _CompoundEnd(self.group, False, part.negated, branch, loop)
                )
                start = part.concurrent_first
                if redirected and start < len(self.done):
                    # The shell opens the redirects first. If one fails, the whole block is skipped.
                    self.done[start].conditional.append(
                        _Conditional(
                            "redirect",
                            self.group,
                            len(self.done) + 1 - start,
                            negated=part.negated,
                        )
                    )
            self.first, self.source = part.first, part.source
            self.concurrent_first = part.concurrent_first
            self.in_pipeline, self.list_start = part.in_pipeline, part.list_start
            self.closed = True

    def connect(self, mark: str) -> None:
        """Called after each separator: what the next command reads."""
        if mark in ("|", "|&"):
            self.source = object()
            self.in_pipeline = True
            for command in self.done[self.first :]:
                command.pipe = command.pipe or self.source
            for command in self.done[self.concurrent_first :]:
                command.in_pipeline = True
        elif mark == "\n" and self.first == len(self.done):
            if self.closed:
                self.in_pipeline = bool(self.parts and self.parts[-1].in_pipeline)
                self.concurrent_first = len(self.done)
            return  # A line may end just after its ``|``.
        else:
            self.source = self.parts[-1].source if self.parts else None
            self.in_pipeline = bool(self.parts and self.parts[-1].in_pipeline)
        self.first = self.concurrent_first = len(self.done)
        self.closed = False

    def redirect_group(self, by: Command) -> None:
        if by.redirected and self.first < len(self.done):
            last = self.done[-1]
            last.compound_ends = [
                end._replace(redirected=True)
                if end.subshell and end.group[:-1] == by.group
                else end
                for end in last.compound_ends
            ]
        for command in self.done[self.first :]:
            if by.output and not command.output and command.pipe is None:
                command.onto = command.onto or by
            if by.source and command.source is self.source:
                command.source, command.input, command.fed = by.source, by.input, by

    def sure(self) -> bool:
        return not (self.blocks or self.skips or any(self.around))

    def enter(self) -> tuple[int, ...]:
        self.groups += 1
        return (*self.group, self.groups)

    def finish_operand(self, operand: _Operand | None) -> None:
        if operand is not None and operand.start < len(self.done):
            self.done[operand.start].conditional.append(
                _Conditional(
                    operand.operator, self.group, len(self.done) - operand.start, operand.branch
                )
            )

    def end(self, operator: str = "") -> None:
        words, last = self.now.words, self.now
        empty = not words and not last.writes
        while words:
            context = (self.group, self.blocks)
            keyword = words[0]
            branch = None
            loop = None
            if keyword in _CLOSES or keyword in ("then", "elif", "else"):
                self.finish_operand(self.operands.pop(context, None))
                self.finish_operand(self.bodies.pop(context, None))
            if keyword in ("elif", "else", "fi"):
                self.finish_operand(self.elif_blocks.pop(context, None))
            if keyword == "elif" and context in self.if_blocks:
                self.elif_blocks[context] = _Operand(
                    keyword, self.command_start, self.if_blocks[context]
                )
            if keyword in ("then", "else") and context in self.if_blocks:
                self.bodies[context] = _Operand(
                    keyword, self.command_start, self.if_blocks[context]
                )
            if keyword == "fi":
                branch = self.if_blocks.pop(context, None)
            if keyword == "done":
                loop = self.loop_blocks.pop(context, None)
                if loop is not None:
                    branch = loop.branch
            self.blocks += words[0] in _OPENS
            self.blocks -= words[0] in _CLOSES and self.blocks > 0
            if keyword == "if":
                self.if_blocks[self.group, self.blocks] = object()
            if keyword in ("while", "until"):
                self.loop_blocks[self.group, self.blocks] = _Loop(
                    keyword, object(), self.command_start
                )
            if keyword in ("for", "select"):
                count = None
                if words[2:] == ["in"]:
                    loop_kind = "empty"
                elif keyword == "select":
                    loop_kind = "select"
                elif words[2:3] != ["in"] or any(
                    re.search(r"[\ufffc$*?\[{}]", word) for word in words[3:]
                ):
                    loop_kind = "maybe-empty"
                else:
                    count = len(words) - 3
                    loop_kind = "single" if count == 1 else "repeatable"
                self.loop_blocks[self.group, self.blocks] = _Loop(
                    loop_kind, object(), self.command_start, count
                )
            if keyword == "do" and context in self.loop_blocks:
                self.finish_operand(self.operands.pop(context, None))
                current = self.loop_blocks[context]
                if current.kind not in ("while", "until"):
                    self.loop_blocks[context] = current._replace(start=self.command_start)
                if current.kind not in ("single", "repeatable"):
                    self.bodies[context] = _Operand(
                        current.kind, self.command_start, current.branch
                    )
            if keyword == "!":
                last.negated = not last.negated
            if words[0] in _BLOCKS:
                self.open(_BLOCKS[words[0]], self.command_start, last.negated)
                last.negated = False
            # In ``} } < file`` the redirect is for the last block only.
            self.close(words[0], last, branch, loop, last.redirected and len(words) == 1)
            if words[0] not in _KEYWORDS:
                break
            words.pop(0)
        last.after, last.group, last.in_block = operator, self.group, self.blocks > 0
        last.sure = self.sure()
        while words and (found := _ASSIGN.fullmatch(words[0])):
            if len(words) == 1 or words[1:2] and _ASSIGN.fullmatch(words[1]):
                self.names[found.group(1)] = found.group(2)
            last.assigns = True
            words.pop(0)
        if words[:1] == ["export"]:
            for word in words[1:]:
                if found := _ASSIGN.fullmatch(word):
                    self.names[found.group(1)] = found.group(2)
        if self.closed and (not words or words[0] in _CLOSES):
            self.redirect_group(last)
        if words or self.now.writes or last.compound_ends:
            last.source = last.source or self.source
            last.in_pipeline = self.in_pipeline
            self.done.append(last)
        if operator == "&":
            for command in self.done[self.list_start :]:
                command.background = True
        continued = empty and operator == "\n" and last.before in ("&&", "||", "|", "|&")
        context = (self.group, self.blocks)
        if operator not in ("(", "|", "|&") and not continued:
            self.finish_operand(self.operands.pop(context, None))
        if operator in ("&&", "||"):
            self.operands[context] = _Operand(operator, len(self.done))
        if operator in (";", "&", "\n") and not continued:
            self.list_start = len(self.done)
        self.now = Command()
        self.command_start = len(self.done)
        # A line may break after an operator, which still joins the two commands.
        self.now.before = last.before if empty and operator == "\n" else operator
        self.now.depth = last.depth if empty and operator == "\n" else self.blocks
        self.now.outer = last.outer if empty else ""
        if operator == "(":
            self.group = self.enter()
            self.around.append(self.skips)
            self.skips = False
            self.now.outer = last.outer if last.before == "(" else last.before
            self.open(")", self.command_start, last.negated)
        elif operator == ")":
            self.close(")", last)
            self.group = self.group[:-1]
            self.skips = self.around.pop() if self.around else False
        else:
            if operator not in ("|", "|&") and not (empty and operator == "\n"):
                self.skips = operator in ("&&", "||")
            self.connect(operator)

    def skip_heredocs(self) -> None:
        """Called just after a newline: take the bodies of the heredocs before it."""
        for mark, command, feeds in self.heredocs:
            lines = []
            while self.at < len(self.text):
                stop = self.text.find("\n", self.at)
                stop = len(self.text) if stop < 0 else stop
                line = self.text[self.at : stop]
                self.at = stop + 1
                if line.strip("\t") == mark:
                    break
                lines.append(line)
            self.feed(command, "\n".join(lines), feeds and command.typed != "<<<")
        self.heredocs = []

    def feed(self, command: Command, text: str, feeds: bool) -> None:
        """Keep the text of a redirect. One for another descriptor hides no standard input."""
        if feeds or command.typed not in ("<<", "<<-", "<<<"):
            command.stdin, command.mixed = text, not feeds

    def expand(self) -> str:
        """The value of the ``$`` expansion or backquote at the cursor."""
        text, start = self.text, self.at
        if text[start] == "`" or text.startswith("$(", start):
            if text[start] == "`":
                stop = text.find("`", start + 1)
                inner = text[start + 1 : stop if stop > 0 else len(text)]
                self.at = stop + 1 if stop > 0 else len(text)
            else:
                stop, depth = start + 2, 1
                while stop < len(text) and depth:
                    depth += {"(": 1, ")": -1}.get(text[stop], 0)
                    stop += 1
                inner, self.at = text[start + 2 : stop - 1], stop
            if inner.split("2>")[0].strip() == _ROOT_COMMAND:
                return self.names.get("ROOT/", UNKNOWN)
            commands = parse(inner, self.names, temp_output=self.temp_output)
            made = self.temp_output(inner, commands) if self.temp_output else self.made(commands)
            group = self.enter()
            for command in commands:
                command.outer = command.outer if command.group else self.now.before
                command.depth += self.now.depth
                command.sure = command.sure and self.sure()
                command.in_pipeline = command.in_pipeline or self.in_pipeline
                command.group = (*group, *command.group)
                command.conditional = [
                    control._replace(owner=(*group, *control.owner))
                    for control in command.conditional
                ]
                command.subshells = [(*group, *parent) for parent in command.subshells]
                command.compound_ends = [
                    end._replace(group=(*group, *end.group)) for end in command.compound_ends
                ]
                command.pipe = command.pipe or object()  # Its output becomes a word.
            self.done += commands
            return made
        found = re.compile(r"\$(?:\{(\w+)[^}]*\}|(\w+))").match(text, start)
        if not found:
            self.at += 1
            return "$"
        self.at = found.end()
        return self.names.get(found.group(1) or found.group(2), UNKNOWN)

    def made(self, commands: list[Command]) -> str:
        """The folder that ``$(mktemp -d)`` prints, as far as it is known."""
        words = commands[-1].words if commands else []
        if words[:1] != ["mktemp"] or "TMPDIR" not in self.names:
            return UNKNOWN
        name = next((w for w in words[1:] if "XXX" in w and not w.startswith("-")), "")
        # A template alone starts at the current folder, not at the temporary one.
        folder = "" if name else self.names["TMPDIR"]
        for at, word in enumerate(words[1:], 1):
            if into := re.fullmatch(r"-[a-oq-z]*p(.*)", word):  # Also ``-dp/tmp``.
                folder = into[1] or "".join(words[at + 1 : at + 2]) or self.names["TMPDIR"]
            elif re.fullmatch(r"-[a-z]*t|--tmpdir(?:=.*)?", word):
                folder = word.partition("=")[2] or self.names["TMPDIR"]
        name = name or "mktemp"
        return name if name.startswith(("/", UNKNOWN)) else os.path.join(folder, name)

    def word(self) -> str:
        text, out = self.text, []
        if text[self.at] == "~" and re.match(r"~(?=[/\s]|$)", text[self.at :]):
            out.append(self.names.get("HOME", "~"))
            self.at += 1
        while self.at < len(text):
            char = text[self.at]
            if char in " \t\r\n;&|()<>":
                break
            if char == "\\":
                if text[self.at + 1 : self.at + 2] != "\n":
                    out.append(text[self.at + 1 : self.at + 2])
                self.at += 2
            elif char == "'":
                stop = text.find("'", self.at + 1)
                stop = len(text) if stop < 0 else stop
                out.append(text[self.at + 1 : stop])
                self.at = stop + 1
            elif char == '"':
                self.at += 1
                while self.at < len(text) and text[self.at] != '"':
                    if text[self.at] == "\\" and text[self.at + 1 : self.at + 2] in '\\"$`\n':
                        out.append(text[self.at + 1 : self.at + 2].strip("\n"))
                        self.at += 2
                    elif text[self.at] in "$`":
                        out.append(self.expand())
                    else:
                        out.append(text[self.at])
                        self.at += 1
                self.at += 1
            elif char in "$`":
                value = self.expand()
                if (bare := self.names.get("BARE/")) and (
                    value == UNKNOWN or re.search(r"[ \t\n*?\[]", value)
                ):
                    value += bare
                out.append(value)
            else:
                out.append(char)
                self.at += 1
        return "".join(out)

    def blanks(self) -> None:
        while self.text[self.at : self.at + 1] in (" ", "\t", "\r"):
            self.at += 1

    def redirect(self) -> None:
        self.now.redirected = True
        found = re.compile(r"&>>|&>|<<<|<<-|<<|<>|<&|>>|>\||>&|<|>").match(self.text, self.at)
        op = found.group() if found else ">"
        number, self.number = self.number, ""
        if op.startswith("<") or number and not number.strip("0"):
            named = "}" if self.text[max(self.at - 1, 0)] == "}" else ""  # As in ``{name}<file``.
            self.now.inputs.append(named + number + op)
        if number.isdecimal():
            number = str(int(number)) if len(number) < 10 else number  # ``00`` is ``0``.
        self.at += len(op)
        self.blanks()
        target = self.word() if self.at < len(self.text) else ""
        opens = op in ("<", "<>", "<<", "<<-", "<<<") or op == "<&" and target in self.now.opened
        if opens:
            files = self.now.opened
            file = files[target] if op == "<&" else target if op in ("<", "<>") else ""
            files[number or "0"] = file
            if number in ("", "0"):
                self.now.source = object()  # Its input is not the pipe before it.
                self.now.input = file
        feeds = number == "0" or not number and "<" in op
        if feeds:
            self.now.typed = op
        if op in ("<<", "<<-"):
            self.heredocs.append((target, self.now, feeds))
        elif op == "<<<":
            self.feed(self.now, target, feeds)
        elif op.startswith(("&>", ">")):
            files = self.now.onto_file
            if not target or op == ">&" and re.fullmatch(r"\d*-?", target):
                # ``1>&3``: the same file as 3 has now.
                files[number or "1"] = files.get(target.rstrip("-"), "")
            else:
                self.now.writes.append(("append" if op.endswith(">>") else "write", target))
                files[number or "1"] = target
                if op.startswith("&") or op == ">&":
                    files["2"] = target
            self.now.output = [files["1"]] if files.get("1") else []

    def read(self) -> list[Command]:
        text = self.text
        while self.at < len(text):
            char = text[self.at]
            if char in " \t\r":
                self.at += 1
            elif char == "\n":
                self.at += 1
                pending = self.heredocs
                self.end("\n")
                self.heredocs = pending
                self.skip_heredocs()
            elif text.startswith("\\\n", self.at):
                self.at += 2
            elif char == "#":
                stop = text.find("\n", self.at)
                self.at = len(text) if stop < 0 else stop
            elif char in "<>" or text.startswith("&>", self.at):
                self.redirect()
            elif char in ";&|()":
                found = re.compile(r"&&|\|\||\|&|.").match(text, self.at)
                operator = found.group() if found else char
                self.at += len(operator)
                self.end(operator)
            else:
                word = self.word()
                if word.isdigit() and text[self.at : self.at + 1] in ("<", ">"):
                    self.number = word
                else:
                    self.now.words.append(word)
        self.end()
        return self.done


def parse(
    text: str,
    names: dict[str, str],
    *,
    temp_output: Callable[[str, list[Command]], str] | None = None,
) -> list[Command]:
    return _Reader(text, names, temp_output).read()


def _split_string(text: str) -> list[str]:
    """The words ``env -S`` makes of ``text``. It knows quotes, but no redirects or operators."""
    words: list[str] = []
    word: str | None = None  # None between two words.
    quote, at = "", 0
    while at < len(text):
        char, after = text[at], text[at + 1 : at + 2]
        at += 1
        # Not isspace(): env keeps a no-break space in its word. Older versions split at a space
        # and a tab only.
        if not quote and (char in " \t\n\v\f\r" or char == "\\" and after == "_"):
            at += char == "\\"
            words += [] if word is None else [word]
            word = None
        elif quote == "'" and not (char == "'" or char == "\\" and after and after in "\\'"):
            word = (word or "") + char
        elif char == "\\" and after:
            at += 1
            if after == "c" and not quote:
                break  # The rest is ignored.
            word = (word or "") + (" " if after == "_" else _ENV_ESCAPES.get(after, after))
        elif char in "'\"" and quote in ("", char):
            quote, word = "" if quote else char, word or ""
        elif char == "#" and word is None:
            break  # A comment.
        elif char == "$" and (name := re.compile(r"\{\w+\}").match(text, at)):
            word, at = (word or "") + UNKNOWN, name.end()
        else:
            word = (word or "") + char
    return words if word is None else [*words, word]


def _unwrap(words: list[str], folder: str = "") -> tuple[list[str], str, bool, bool]:
    """A command without its wrappers, the folder it runs in when the shell is in ``folder``, and
    whether the shell can run it itself, and whether that depends on the shell's wrappers.

    There are no words for a ``cd``, ``pushd`` or ``popd`` that does not move the shell.
    """
    in_shell = True  # Whether the shell runs the command itself, whatever wrappers follow.
    uncertain = False
    while words and (name := os.path.basename(words[0])) in _WRAPPERS:
        keeps = _IN_SHELL.get(words[0])  # By the full word: /usr/bin/command is a program.
        in_shell = in_shell and keeps is not None
        uncertain = uncertain or words[0] == "command"
        words, start = words[1:], folder
        while words and (words[0].startswith("-") or _ASSIGN.fullmatch(words[0])):
            in_shell = in_shell and bool(keeps and keeps.fullmatch(words[0]))
            uncertain = uncertain or (name == "builtin" and words[0] == "--")
            if name == "env" and (text := _ENV_SPLIT.fullmatch(words[0])):
                given = text["short"] or (text["long"] or "")[1:]
                size = 1 if text["short"] or text["long"] is not None else 2
                given = given if size == 1 else "".join(words[1:2])
                # The new words can hold options of ``env`` too.
                words = _split_string(given) + words[size:]
                continue
            size = 2 if words[0] in _WRAPPER_VALUES.get(name, ()) else 1
            if name == "env" and (into := _ENV_FOLDER.fullmatch(words[0])):
                to = into["short"] or (into["long"] or "")[1:]
                if not into["short"] and into["long"] is None:
                    to, size = "".join(words[1:2]), 2
                # The last one counts. An unknown folder may be anywhere, not only below this one.
                folder = to if to.startswith(UNKNOWN) else os.path.join(start, to)
            ends = keeps and words[0] == "--"
            words = words[size:]
            if ends:
                break  # The next word is the command, even when it looks like an option.
        if name == "timeout":
            words = words[1:]
    if words and os.path.basename(words[0]) in _MOVES and not (in_shell and words[0] in _MOVES):
        words = []  # A program, or a lookup of the name: the shell stays in its folder.
    return words, folder, in_shell, in_shell and uncertain


def _plain(args: list[str]) -> list[str]:
    """The arguments that are not options."""
    if "--" in args:
        cut = args.index("--")
        return [a for a in args[:cut] if not a.startswith("-")] + args[cut + 1 :]
    return [a for a in args if not a.startswith("-")]


def _has(args: list[str], letters: str, *names: str) -> bool:
    short = re.compile(rf"-[A-Za-z]*[{letters}]")
    return any(a in names or short.match(a) and not a.startswith("--") for a in args)


def _onto(args: list[str], recursive: bool) -> list[tuple[str, str]]:
    """What ``cp a b dest`` writes: ``dest`` itself, or the same names inside it."""
    plain = _plain(args)
    into = next((args[i + 1] for i, a in enumerate(args[:-1]) if a == "-t"), None)
    into = into or next((a.split("=", 1)[1] for a in args if a.startswith("--target-dir")), None)
    if into is None and len(plain) < 2:
        return []
    sources, dest = (plain, into) if into else (plain[:-1], plain[-1])
    mode = "remove" if recursive else "write"
    inside = [(mode, os.path.join(str(dest), os.path.basename(s.rstrip("/")))) for s in sources]
    return [("write", str(dest)), *inside]


def _find(args: list[str]) -> list[tuple[str, str]]:
    stop = next((i for i, a in enumerate(args) if a.startswith(("-", "(", "!"))), len(args))
    then = args[stop:]
    runs = [then[i + 1] for i, a in enumerate(then[:-1]) if a in ("-exec", "-execdir", "-ok")]
    if "-delete" not in then and not any(os.path.basename(r) in _REMOVERS for r in runs):
        return []
    names = [then[i + 1] for i, a in enumerate(then[:-1]) if a in ("-name", "-iname")]
    return [("find:" + "\n".join(names), start) for start in args[:stop] or ["."]]


def _chmod(args: list[str]) -> list[tuple[str, str]]:
    """The files of a ``chmod``: all its arguments but the mode, which may be ``--reference``."""
    cut = args.index("--") if "--" in args else len(args)
    options, has_mode = [], False
    left = iter(args[:cut])
    for word in left:
        if found := _REFERENCE.fullmatch(word):
            has_mode = True
            if found[1] is None:
                next(left, None)  # The file whose mode it takes.
        else:
            has_mode = has_mode or bool(_DASH_MODE.match(word))
            options.append(word)
    mode = "chmod-tree" if any(map(_RECURSIVE.fullmatch, options)) else "chmod"
    return [(mode, a) for a in _plain(options + args[cut:])[0 if has_mode else 1 :]]


def _operations(words: list[str]) -> list[tuple[str, str]]:
    name, args = os.path.basename(words[0]), words[1:]
    if name in _REMOVERS:
        return [("remove", a) for a in _plain(args)]
    if name == "mv":
        sources = _plain(args)[:-1] if "-t" not in args else _plain(args)
        return [("remove", s) for s in sources] + _onto(args, recursive=True)
    if name in _COPIERS:
        return _onto(args, recursive=_has(args, "rRa", "--recursive", "--archive"))
    if name == "tee":
        mode = "append" if _has(args, "a", "--append") else "write"
        return [(mode, a) for a in _plain(args)]
    if name == "truncate":
        return [("write", a) for a in _plain(args)]
    if name in ("perl", "ruby"):
        # The rest of -Mstrict, -Ilib or -rjson is a name, not more flags.
        args = [a for a in args if not re.match(r"-[MmIr]\w", a)]
    if name in ("sed", "gsed", "perl", "ruby") and _has(args, "i", "--in-place"):
        return [("write", a) for a in _plain(args)]
    if name == "sed" and any(a.startswith("--in-place") for a in args):
        return [("write", a) for a in _plain(args)]
    if name == "dd":
        return [("write", a[3:]) for a in args if a.startswith("of=")]
    if name == "chmod":
        return _chmod(args)
    if name == "find":
        return _find(args)
    if name == "git" and args[:1] == ["rm"]:
        return [("remove", a) for a in _plain(args[1:])]
    if name == "git" and args[:1] == ["mv"]:
        return [("remove", a) for a in _plain(args[1:])[:-1]] + _onto(args[1:], recursive=True)
    return []


def scripts(text: str, depth: int = 0) -> list[str]:
    """The words and input of each interpreter ``text`` runs. Such a program can write by itself."""
    found: list[str] = []
    for command in parse(text, {"HOME": os.path.expanduser("~")}):
        words, _, _, _ = _unwrap(command.words)
        name = os.path.basename(words[0]) if words else ""
        if INTERPRETER.fullmatch(name):
            found.append("\n".join([*words, command.stdin]))
        elif name in SHELLS and depth < 4:
            flag = next((i for i, w in enumerate(words) if re.fullmatch(r"-[a-z]*c", w)), None)
            script = command.stdin if flag is None else "".join(words[flag + 1 : flag + 2])
            found += scripts(script, depth + 1)
    return found


# These change no file, so a file read after them is the one on disk now.
_READERS = {
    *("cd", "pushd", "echo", "printf", "export", "set", "test", "[", "true", ":", "cat", "jq"),
    *("ls", "head", "tail", "wc", "sleep", "pwd", "date", "grep", "linear", "popd"),
    *_CLOSES,
}


class Run:
    """One simple command, with what is known about its input before the shell runs."""

    def __init__(self, words: list[str], stdin: str, folder: str, settled: bool, quoted: bool):
        self.words, self.stdin, self.folder = words, stdin, folder
        self.settled, self.quoted = settled, quoted
        self.repeats = False  # It is in a loop, a function or another block, or under ``xargs``.
        self.typed, self.mixed = "", False  # As in ``Command``.

    def file(self, path: str) -> str:
        """The text of ``path`` as this command will read it."""
        if path == "-":
            return self.stdin_text()
        if not self.settled:
            raise Unreadable("the same command can change its file first")
        full = os.path.join(self.folder, os.path.expanduser(path))
        if UNKNOWN in path:
            raise Unreadable("the name of its file is built by the shell")
        if UNKNOWN in full:
            raise Unreadable("the folder of its file is not certain: name its full path")
        try:
            with open(full, encoding="utf-8") as file:
                return file.read()
        except (OSError, ValueError) as exc:
            raise Unreadable(f"the file {path} cannot be read ({type(exc).__name__})") from None

    def stdin_text(self) -> str:
        if self.mixed or self.stdin and self.typed not in ("<<", "<<-", "<<<"):
            raise Unreadable("another redirect takes the place of its input")
        # The shell fills in a heredoc only when its mark has no quotes. It takes out a backslash
        # before another one, or before the end of a line, too.
        special = r"[$`]" if self.typed == "<<<" else r"[$`]|\\[\\\n]"
        filled = UNKNOWN in self.stdin or not self.quoted and re.search(special, self.stdin)
        if not self.stdin or filled:
            raise Unreadable("its input comes from another command or is built by the shell")
        return self.stdin


class _Folders:
    """The folder each command starts in, or UNKNOWN when a ``cd`` may not have run."""

    def __init__(self, cwd: str):
        # By subshell: its folder, whether this list of commands moved, and whether it might not.
        self.known: dict[tuple[int, ...], tuple[str, bool, bool]] = {(): (cwd, False, False)}
        # By subshell: its last move may not have run. A move to an unknown folder did run.
        self.lost: dict[tuple[int, ...], bool] = {(): False}

    def _step(self, group: tuple[int, ...], operator: str, depth: int) -> None:
        """Take the operator before a command into account."""
        folder, moved, maybe = self.known[group]
        if operator not in ("&&", "|", "|&"):
            # Another list starts. "a && cd b" may not have moved, and "cd b && c &" did not.
            lost = maybe or moved and operator == "&"
            folder = UNKNOWN if lost else folder
            self.lost[group] = self.lost[group] or lost
            # Inside a block, the list around the block goes on.
            moved = moved and (operator == "||" or depth > 0)
            maybe = False
        self.known[group] = (folder, moved, maybe)

    def enter(self, command: Command) -> str:
        group = command.group
        if group in self.known:
            self._step(group, command.before, command.depth)
        else:
            around = next(
                group[:size] for size in range(len(group), -1, -1) if group[:size] in self.known
            )
            self._step(around, command.outer, command.depth)
            self.known[group] = (self.known[around][0], False, False)
            self.lost[group] = self.lost[around]
        return self.known[group][0]

    def end(self) -> None:
        """The text ends, and so does its last list of commands."""
        self._step((), ";", 0)

    def move(self, command: Command, words: list[str], back: str | None = None) -> None:
        """Follow a ``cd``, ``pushd`` or ``popd``. ``back`` is the folder it returns to, if known."""
        name, plain = os.path.basename(words[0]), _plain(words[1:])
        to = "".join(plain[:1])
        dashed = any(w[:1] == "-" for w in words[1:])
        lost = name == "popd" or to == "-" or name == "pushd" and (dashed or to[:1] in ("", "+"))
        if lost:
            to = UNKNOWN  # The shell's own list of folders decides.
        # The shell refuses two folders or an unknown option, and stays where it is.
        flags = words[1 : words.index("--") if "--" in words else None]
        wrong = [w for w in flags if w[:1] == "-" and not re.fullmatch(r"-[LPe@]+", w)]
        lost = lost or bool(wrong) or len(plain) > 1
        to = UNKNOWN if lost else to or os.path.expanduser("~")
        if back is not None:
            to, lost = back, False
        self.land(command, to, lost)

    def land(self, command: Command, to: str, lost: bool) -> None:
        """``command`` leaves the shell in ``to``, if it runs. ``lost``: its last move may not."""
        folder = self.known[command.group][0]
        pipe = ("|", "|&")
        if command.in_block or command.before in ("||", *pipe) or command.after in ("&", *pipe):
            to, lost = UNKNOWN, True
        maybe = command.before == "&&"
        # An unknown folder may be anywhere, not only below this one.
        to = to if to.startswith(UNKNOWN) else os.path.join(folder, to)
        self.known[command.group] = (to, True, maybe)
        self.lost[command.group] = lost


def runs(text: str, cwd: str, depth: int = 0) -> list[Run]:
    """Every simple command of ``text`` in order, also inside ``bash -c`` and ``eval``."""
    marks = re.findall(r"(?<!<)<<(?!<)-?\s*(.)", text)
    quoted = bool(marks) and all(mark in "\\'\"" for mark in marks)
    found: list[Run] = []
    folders, settled = _Folders(cwd), True
    for command in parse(text, {"HOME": os.path.expanduser("~"), "PWD": cwd}):
        folder = folders.enter(command)
        settled = settled and all(path == "/dev/null" for _, path in command.writes)
        words, inside, _, _ = _unwrap(command.words, folder)
        if not words:
            continue
        name = os.path.basename(words[0])
        around = command.words[: len(command.words) - len(words)]
        repeats = command.in_block or any(os.path.basename(word) == "xargs" for word in around)
        if name in _MOVES:
            folders.move(command, words)
        elif name in SHELLS | {"eval"} and depth < 4:
            flag = next((i for i, w in enumerate(words) if re.fullmatch(r"-[a-z]*c", w)), None)
            script = command.stdin if flag is None else "".join(words[flag + 1 : flag + 2])
            inner = runs(" ".join(words[1:]) if name == "eval" else script, inside, depth + 1)
            for run in inner:
                run.settled = run.settled and settled
                run.repeats = run.repeats or repeats
            found += inner
        else:
            found.append(Run(words, command.stdin, inside, settled, quoted))
            found[-1].repeats = repeats
            found[-1].typed, found[-1].mixed = command.typed, command.mixed
        writes = name == "curl" and any(re.match(r"-[a-zA-Z]*[oO]|--(?:out|rem)", w) for w in words)
        settled = settled and (name in _READERS or name == "curl" and not writes)
    return found


class Step:
    """One simple command, without its wrappers, and the folder it runs in."""

    def __init__(self, words: list[str], command: Command, folder: str, inside: str):
        self.words, self.folder = words, inside
        # The shell opens the redirects in its own folder, not in the one of ``env -C``.
        self.writes = [(mode, path, folder) for mode, path in command.writes]
        self.output = [(path, folder) for path in command.output]  # Where its output goes.
        self.source, self.pipe = command.source, command.pipe
        self.input = (command.input, folder)  # The file it reads, empty if there is none.
        self.sure = command.sure


class _Place(NamedTuple):
    """A possible directory, certainty and directory stack after a command."""

    folder: str
    known: str
    lost: bool
    past: tuple[str, tuple[str, ...]]
    move_succeeded: bool | None = None


def _loop_path(path: str) -> str:
    """Coalesce spellings only when resolving symlinks gives the same answer."""
    if UNKNOWN in path:
        return path
    normalized = os.path.normpath(path)
    return normalized if normalized == os.path.realpath(path) else path


class _StepState:
    """Directory and redirection state for one possible execution of a shell."""

    def __init__(self, cwd: str, place: _Place | None):
        self.folders = {(): cwd}
        self.certain = _Folders(cwd)
        self.pasts: dict[tuple[int, ...], tuple[str, tuple[str, ...]]] = {(): (UNKNOWN, ())}
        self.starts: dict[tuple[int, ...], dict[Command, str]] = {}
        self.iterations: dict[object, tuple[int, frozenset[tuple]]] = {}
        self.loop_status: dict[object, bool | None] = {}
        self.loop_places: set[tuple[int, ...]] = set()
        self.break_loop: object | None = None
        self.move_status: dict[tuple[int, ...], bool] = {}
        self.block_status: dict[object, bool] = {}  # Whether a body has run in this block.
        self.active_subshells: set[tuple[int, ...]] = set()
        self.resume_at = 0
        if place:
            self.certain.known[()] = (place.known, False, False)
            self.certain.lost[()] = place.lost
            self.pasts[()] = place.past

    def fork(self) -> _StepState:
        state = copy(self)
        state.folders, state.pasts, state.starts = (
            self.folders.copy(),
            self.pasts.copy(),
            {group: entries.copy() for group, entries in self.starts.items()},
        )
        state.certain = copy(self.certain)
        state.certain.known, state.certain.lost = (
            self.certain.known.copy(),
            self.certain.lost.copy(),
        )
        state.move_status = self.move_status.copy()
        state.block_status = self.block_status.copy()
        state.iterations = self.iterations.copy()
        state.loop_status = self.loop_status.copy()
        state.loop_places = self.loop_places.copy()
        state.active_subshells = self.active_subshells.copy()
        return state

    def key(self, *, convergence: bool = False, ignore_iteration: object | None = None) -> tuple:
        if convergence:
            folders = {group: _loop_path(path) for group, path in self.folders.items()}
            pasts = {
                group: (_loop_path(last), tuple(map(_loop_path, stack)))
                for group, (last, stack) in self.pasts.items()
            }
            starts = {
                group: {command: _loop_path(path) for command, path in entries.items()}
                for group, entries in self.starts.items()
            }
            known = {
                group: (_loop_path(path), moved, maybe)
                for group, (path, moved, maybe) in self.certain.known.items()
            }
        else:
            folders, pasts, starts, known = (
                self.folders,
                self.pasts,
                self.starts,
                self.certain.known,
            )
        return (
            frozenset(folders.items()),
            frozenset(pasts.items()),
            frozenset(
                (group, frozenset(entries.items())) for group, entries in starts.items() if entries
            ),
            frozenset(
                (branch, count)
                for branch, (count, _) in self.iterations.items()
                if branch is not ignore_iteration
            )
            if convergence
            else frozenset(self.iterations.items()),
            frozenset(self.loop_status.items()),
            frozenset(self.loop_places),
            self.break_loop,
            frozenset(known.items()),
            frozenset(self.certain.lost.items()),
            frozenset(self.move_status.items()),
            frozenset(self.block_status.items()),
            frozenset(self.active_subshells),
            0 if convergence else self.resume_at,
        )

    def end(self) -> _Place:
        self.certain.end()
        return _Place(
            self.folders[()],
            self.certain.known[()][0],
            self.certain.lost[()],
            self.pasts[()],
            self.move_status.get(()),
        )

    def close(
        self,
        command: Command,
        skipped: bool,
        repeat: list[tuple[_Loop, _StepState, _StepState | None]] | None,
    ) -> bool:
        needs_repeat = False
        for end in command.compound_ends:
            if skipped and not end.subshell:
                continue
            owner = end.group
            status = self.move_status.get(owner)
            if end.subshell:
                if owner not in self.active_subshells:
                    continue
                self.active_subshells.remove(owner)
                self.move_status.pop(owner, None)
                self.folders.pop(owner, None)
                self.pasts.pop(owner, None)
                self.loop_places.discard(owner)
                self.certain.known.pop(owner, None)
                self.certain.lost.pop(owner, None)
                self.starts.pop(owner, None)
                owner = owner[:-1]
            body_skipped = self.block_status.pop(end.branch, None) is False
            loop = end.loop
            if loop:
                completed, previous_states = self.iterations.pop(loop.branch, (0, frozenset()))
                completed += 1
                previous_status = self.loop_status.pop(loop.branch, True)
                if body_skipped:
                    # EOF can give select a failure status even before its first iteration.
                    status = None if loop.kind == "select" else previous_status
                elif self.break_loop is loop.branch:
                    self.break_loop = None
                elif repeat is not None and loop.kind not in ("single", "empty"):
                    can_repeat = loop.count is None or completed < loop.count
                    if loop.kind == "select" and command.input == "/dev/null":
                        can_repeat = False
                    if can_repeat:
                        next_iteration = self.fork()
                        if loop.count is not None:
                            next_iteration.iterations[loop.branch] = completed, previous_states
                            needs_repeat = True
                        next_iteration.loop_status[loop.branch] = status
                        repeat.append((loop, next_iteration, self if needs_repeat else None))
                    if loop.kind == "select":
                        status = None
            elif body_skipped:
                status = True
            if loop and owner in self.starts:
                self.starts[owner].pop(command, None)
            if status is None or end.redirected or command.in_pipeline or command.background:
                self.move_status.pop(owner, None)
            else:
                self.move_status[owner] = status != end.negated
        return not needs_repeat


def steps(text: str, cwd: str, names: dict[str, str] | None = None, depth: int = 0) -> list[Step]:
    """Every simple command of ``text`` in order, also inside ``bash -c`` and ``eval``."""
    return _steps(text, cwd, names or {}, depth, budget=None)[0]


def _eval_text(words: list[str]) -> str:
    return " ".join(words[2:] if words[1:2] == ["--"] else words[1:])


def _shell_text(command: Command, words: list[str]) -> str:
    flag = next((i for i, w in enumerate(words) if re.fullmatch(r"-[a-z]*c", w)), None)
    return command.stdin if flag is None else "".join(words[flag + 1 : flag + 2])


def _has_file_target(command: Command, names: dict[str, str], depth: int) -> bool:
    words, folder, in_shell, _ = _unwrap(command.words)
    if step_operations(Step(words, command, "", folder)):
        return True
    if not words or depth == 4:
        return False
    name = os.path.basename(words[0])
    if name == "eval":
        script = _eval_text(words) if in_shell and words[0] == "eval" else " ".join(words[1:])
    elif name in SHELLS:
        script = _shell_text(command, words)
    else:
        return False
    return bool(_DYNAMIC_TEXT.search(script)) or any(
        _has_file_target(inner, names, depth + 1) for inner in parse(script, names.copy())
    )


def _certain_command(command: Command) -> bool:
    return (
        command.sure
        and not command.in_block
        and command.before not in ("&&", "||", "|", "|&")
        and command.after not in ("&", "|", "|&")
        and not (command.redirected or command.onto or command.fed)
    )


def _keeps_directories(command: Command, names: dict[str, str], depth: int) -> bool:
    """Whether a later move may still rely on the directories currently on disk."""
    words, _, in_shell, _ = _unwrap(command.words)
    if not words or command.writes or command.onto:
        return False
    if words[0] in _READERS:
        return True
    if depth == 4 or not in_shell or words[0] != "eval":
        return False
    script = _eval_text(words)
    return not _DYNAMIC_TEXT.search(script) and all(
        _keeps_directories(inner, names, depth + 1) for inner in parse(script, names.copy())
    )


def _certain_move(
    command: Command, words: list[str], folder: str, here: str, raw: str, to: str, lost: bool
) -> bool:
    if not _certain_command(command) or lost or here != folder or UNKNOWN in to:
        return False
    # The literal eval check has already proved the operand passes through unchanged.
    # CDPATH can still select a different directory for a bare relative path.
    if words[0] != "cd" or words[1:-1] not in ([], ["-L"], ["-P"]):
        return False
    if not words[-1].startswith(("/", "./", "../")):
        return False
    if words[1:-1] == ["-L"]:
        return _logical_cd_destination(raw) == to
    if words[1:-1] != ["-P"] and _logical_cd_destination(raw) is None:
        return False
    return _enterable(raw) and _enterable(to)


def _enterable(path: str) -> bool:
    return os.path.isdir(path) and os.access(path, os.X_OK)


def _logical_cd_destination(path: str) -> str | None:
    """Check each logical prefix a parent component would remove."""
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    root = "//" if path.startswith("//") and not path.startswith("///") else "/"
    directory = root
    for part in path.split(os.sep):
        if part == "..":
            if not os.path.isdir(directory):
                return None
            directory = os.path.dirname(directory)
        elif part not in ("", "."):
            directory = os.path.join(directory, part)
    return directory if _enterable(directory) else None


def _eval_cd_paths(words: list[str], path: str, *, stable_directories: bool) -> tuple[str, ...]:
    """Keep the working-directory spellings a subsequent logical move can use."""
    if words[0] != "cd" or UNKNOWN in path:
        return (path,)
    cut = words.index("--") if "--" in words else len(words)
    modes = [
        mode
        for flag in words[1:cut]
        if re.fullmatch(r"-[LPe@]+", flag)
        for mode in flag
        if mode in "LP"
    ]
    logical, physical = os.path.normpath(path), os.path.realpath(path)
    if modes[-1:] == ["P"]:
        return (physical,)
    if modes[-1:] == ["L"]:
        if logical != physical and (
            not stable_directories or (_logical_cd_destination(path) is None and _enterable(path))
        ):
            # Bash may fall back to a physical move, and earlier commands can change
            # which route is usable by the time cd runs.
            return (logical, physical)
        return (logical,)
    return (path,) if logical == physical else (logical, physical)


def _steps(
    text: str,
    cwd: str,
    names: dict[str, str],
    depth: int,
    budget: _EvalBudget | None,
    place: _Place | None = None,
    keep_end: bool = False,
    stable_directories: bool = True,
) -> tuple[list[Step], list[_Place]]:
    home = os.path.expanduser("~")
    temp = os.environ.get("TMPDIR") or "/tmp"
    names = {"HOME": home, "TMPDIR": temp, **names, "PWD": cwd}
    found: list[Step] = []
    commands = parse(text, names)
    dynamic = bool(budget and _DYNAMIC_TEXT.search(text))
    literal_moves = place is not None and bool(_LITERAL_CD_SCRIPT.fullmatch(text))
    last_target: dict[tuple[int, ...], int] = {}
    if budget and not dynamic:
        for index, command in enumerate(commands):
            if _has_file_target(command, names, depth):
                for size in range(len(command.group) + 1):
                    last_target[command.group[:size]] = index
    # A move in a subshell can affect its exit status even though its folder stays local.
    subshells = {group for command in commands for group in command.subshells}
    for group in sorted(subshells, key=len):
        last_target[group] = max(last_target.get(group, -1), last_target.get(group[:-1], -1))
    loop_members = set()
    loops: list[tuple[int, tuple[int, ...], _Loop]] = []
    counted_boundaries: dict[int, int] = {}
    # For each break or continue: whether its count is known, the ends it can jump to, and
    # whether it leaves the loop there.
    loop_transfers: dict[int, tuple[bool, list[tuple[int, _Loop, bool]]]] = {}
    if budget:
        for index, command in enumerate(commands):
            for end in command.compound_ends:
                if end.loop and (
                    dynamic
                    or (keep_end and not end.group)
                    or last_target.get(end.group, -1) >= end.loop.start
                ):
                    if end.loop.count is not None and end.loop.count > 1:
                        counted_boundaries[index] = min(
                            end.loop.start, counted_boundaries.get(index, end.loop.start)
                        )
                    last_target[end.group] = max(index, last_target.get(end.group, -1))
                    loops.append((index, end.group, end.loop))
        # Backwards, so that the innermost loop around a command is the last active one.
        active: list[tuple[int, tuple[int, ...], _Loop]] = []
        by_group: dict[tuple[int, ...], list[tuple[int, _Loop]]] = {}
        for index in range(len(commands) - 1, -1, -1):
            while active and active[-1][2].start > index:
                by_group[active.pop()[1]].pop()
            while loops and loops[-1][0] == index:
                active.append(loops.pop())
                end_index, group, loop = active[-1]
                by_group.setdefault(group, []).append((end_index, loop))
            if not active:
                continue
            loop_members.add(index)
            inner = commands[index]
            around = by_group.get(inner.group)
            if around and inner.words[:1] in (["break"], ["continue"]):
                count = (inner.words[1:2] or ["1"])[0]
                leaves = inner.words[0] == "break"
                if re.fullmatch(r"[+-]?0+", count):
                    # Bash exits the outermost loop with failure. Keep fallthrough for
                    # shells that reject the count without leaving the loop.
                    loop_transfers[index] = False, [(*around[0], True)]
                elif count.isascii() and count.isdecimal() and len(count) < 10:
                    ends = [(*around[-min(int(count), len(around))], leaves)]
                    loop_transfers[index] = True, ends
                else:
                    ends = [(*end, leaves) for end in reversed(around)]
                    # With a count below 1, bash fails and leaves every loop, also for continue.
                    ends += [] if leaves else [(*around[0], True)]
                    loop_transfers[index] = False, ends
    # A replay starts inside the already-entered loop. Enclosing short-circuit
    # operands are tested only on entry to the compound command.
    pending: deque[tuple[int, list[_StepState], int]] = deque([(0, [_StepState(cwd, place)], -1)])
    seen_iterations = set()
    ends: dict[_Place, None] = {}
    while pending:
        index, states, replay_end = pending.popleft()
        if index == len(commands):
            if keep_end:
                ends.update(dict.fromkeys(state.end() for state in states))
            continue
        boundary = counted_boundaries.get(index)
        if boundary is not None and boundary < index:
            # Inner replays can still deliver more states to this boundary.
            # Wait until those paths arrive, then close the iteration together.
            if any(boundary <= at < index for at, _, _ in pending):
                pending.append((index, states, replay_end))
                continue
            arrivals = deque()
            while pending:
                at, batch, replay = pending.popleft()
                if at == index:
                    states.extend(batch)
                else:
                    arrivals.append((at, batch, replay))
            pending = arrivals
        command = commands[index]
        directory_used = dynamic or (keep_end and not command.group)
        directory_used = directory_used or last_target.get(command.group, -1) > index
        concurrent = command.background or command.in_pipeline
        successors: list[_StepState] = []
        skipped: set[_StepState] = set()
        for state in states:
            successors.append(state)
            if index < state.resume_at:
                skipped.add(state)
                # A jump can leave blocks it was in. The next iteration enters them again.
                for end in command.compound_ends:
                    state.block_status.pop(end.branch, None)
                    state.iterations.pop(end.branch, None)
                    state.loop_status.pop(end.branch, None)
                continue
            state.resume_at = 0
            if budget is not None:
                for control in sorted(
                    command.conditional,
                    key=lambda control: (-control.length, control.operator == "redirect"),
                ):
                    if replay_end >= 0 and index + control.length > replay_end:
                        continue
                    if control.branch in state.loop_status and control.operator in (
                        "maybe-empty",
                        "select",
                    ):
                        continue
                    status = state.move_status.get(control.owner)
                    if control.operator in ("elif", "else"):
                        status = state.block_status.get(control.branch, False)
                    if control.operator == "empty":
                        status = False
                    if control.operator in ("maybe-empty", "select", "redirect"):
                        status = None
                    relevant = dynamic or (keep_end and not control.owner)
                    relevant = relevant or last_target.get(control.owner, -1) > index
                    if not relevant:
                        continue
                    skip_on_success = control.operator in ("||", "elif", "else", "until")
                    if status is skip_on_success or status is None:
                        bypassed = state
                        if status is None:
                            budget.fork()
                            bypassed = state.fork()
                            successors.append(bypassed)
                        bypassed.resume_at = index + control.length
                        skipped.add(bypassed)
                        if control.operator in ("&&", "||"):
                            bypassed.move_status[control.owner] = skip_on_success
                        if control.operator == "redirect":
                            bypassed.move_status[control.owner] = False
                            if control.negated:  # Bash fails here too, and dash succeeds.
                                bypassed.move_status.pop(control.owner)
                        if control.operator == "then":
                            bypassed.block_status.setdefault(control.branch, False)
                        if control.operator in ("while", "until", "empty", "maybe-empty", "select"):
                            bypassed.block_status[control.branch] = False
                        if bypassed is state:
                            break
                    if control.operator in ("then", "else"):
                        state.block_status[control.branch] = True
                if state in skipped:
                    continue
                for group in command.subshells:
                    if group not in state.active_subshells:
                        state.active_subshells.add(group)
                        state.move_status.pop(group[:-1], None)
            if not any(not end.subshell for end in command.compound_ends):
                state.move_status.pop(command.group, None)
            found.extend(
                _read_step(
                    command,
                    state,
                    names,
                    depth,
                    budget,
                    place is not None,
                    literal_moves,
                    directory_used,
                    stable_directories and not (dynamic or concurrent),
                    successors,
                    index in loop_members,
                )
            )
            if budget and index in loop_transfers and not concurrent:
                known, destinations = loop_transfers[index]
                for target, loop, leaves in destinations:
                    jumped = state
                    # A redirect that fails keeps the builtin from running, so the body goes on.
                    if not known or command.redirected:
                        budget.fork()
                        jumped = state.fork()
                        successors.append(jumped)
                    jumped.resume_at = target
                    if known:
                        jumped.move_status[command.group] = True
                    else:
                        jumped.move_status.pop(command.group, None)
                    if leaves:
                        jumped.break_loop = loop.branch
        repeat: list[tuple[_Loop, _StepState, _StepState | None]] = []
        next_states = [
            state
            for state in successors
            if state.resume_at > index + 1
            or state.close(
                command,
                skipped=state in skipped,
                repeat=repeat if budget and index in loop_members else None,
            )
        ]
        if budget and stable_directories:
            stable_directories = _keeps_directories(command, names, depth)
        if budget:
            batches: dict[_Loop, list[tuple[_StepState, _StepState | None]]] = {}
            for loop, state, finished in repeat:
                state.resume_at = 0
                batches.setdefault(loop, []).append((state, finished))
            for loop, batch in batches.items():
                if loop.count is not None:
                    current = frozenset(
                        state.key(convergence=True, ignore_iteration=loop.branch)
                        for state, _ in batch
                    )
                    previous = {state.iterations[loop.branch][1] for state, _ in batch}
                    if previous == {current}:
                        next_states.extend(
                            finished for _, finished in batch if finished is not None
                        )
                        continue
                    for state, _ in batch:
                        count, _ = state.iterations[loop.branch]
                        state.iterations[loop.branch] = count, current
                replay = []
                for state, _ in batch:
                    key = loop, state.key(convergence=True), stable_directories
                    if key in seen_iterations:
                        continue
                    seen_iterations.add(key)
                    budget.fork()
                    replay.append(state)
                if replay:
                    pending.append((loop.start, replay, index))
        if next_states:
            pending.appendleft(
                (
                    index + 1,
                    list({state.key(): state for state in next_states}.values())
                    if len(next_states) > 1
                    else next_states,
                    -1,
                )
            )
    return found, list(ends)


def _child_steps(
    text: str,
    cwd: str,
    names: dict[str, str],
    depth: int,
    budget: _EvalBudget | None,
    stable_directories: bool,
) -> list[Step]:
    if budget is None:
        return _steps(text, cwd, names, depth, budget, stable_directories=stable_directories)[0]
    bindings = frozenset((name, value) for name, value in names.items() if name != "PWD")
    key = text, cwd, bindings, depth, stable_directories
    if key not in budget.children:
        budget.children[key] = _steps(
            text, cwd, names, depth, budget, stable_directories=stable_directories
        )[0]
    return [copy(step) for step in budget.children[key]]


def _read_step(
    command: Command,
    state: _StepState,
    names: dict[str, str],
    depth: int,
    budget: _EvalBudget | None,
    inside_eval: bool,
    literal_moves: bool,
    directory_used: bool,
    stable_directories: bool,
    successors: list[_StepState],
    in_loop: bool,
) -> list[Step]:
    folders, certain, pasts, starts = state.folders, state.certain, state.pasts, state.starts
    group = command.group
    while group not in folders:
        group = group[:-1]
    entries = starts.get(command.group)
    folder = entries.get(command, folders[group]) if entries is not None else folders[group]
    if entries is not None and not any(end.loop for end in command.compound_ends):
        entries.pop(command, None)
    for by in (command.onto, command.fed):
        if by:
            entries = starts.setdefault(by.group, {})
            if by not in entries:
                near = by.group
                while near not in folders:
                    near = near[:-1]
                entries[by] = folders[near]
    here = certain.enter(command)
    words, inside, in_shell, uncertain_wrapper = _unwrap(command.words, folder)
    this = Step(words, command, folder, inside)
    if command.onto and not command.output:
        this.output = [
            (path, starts[command.onto.group][command.onto]) for path in command.onto.output
        ]
    if command.fed:
        this.input = (command.input, starts[command.fed.group][command.fed])
    name = os.path.basename(words[0]) if words else ""
    inner: list[Step] = []
    if name in _MOVES:
        to = (_plain(words[1:]) or [os.path.expanduser("~")])[0]
        tracked_stack = in_loop or group in state.loop_places
        last, stack = (
            (UNKNOWN, ()) if certain.lost[command.group] and not tracked_stack else pasts[group]
        )
        previous_folder = folder if tracked_stack else here
        back = None
        if name == "cd":
            if "-" in words[1:]:
                to = back = last
        elif any(w[:1] in ("-", "+") for w in words[1:]):
            to = UNKNOWN  # It turns the list, or changes only the list.
        elif name == "pushd" and len(words) > 1:
            stack = (previous_folder, *stack)
        elif len(words) > 1 or not stack:
            to = UNKNOWN  # It fails.
        else:
            to = back = stack[0]
            stack = (previous_folder, *stack[1:]) if name == "pushd" else stack[1:]
        # An unknown folder may be anywhere, not only below this one.
        to = to if to.startswith(UNKNOWN) else os.path.join(folder, to)
        destinations = (
            _eval_cd_paths(words, to, stable_directories=stable_directories)
            if (inside_eval or in_loop) and budget and directory_used
            else (to,)
        )
        uncertain_eval_move = (
            inside_eval
            and budget is not None
            and directory_used
            and (
                not literal_moves
                or not stable_directories
                or (len(destinations) > 1 and os.path.realpath(destinations[0]) != destinations[1])
                or not _certain_move(
                    command, words, folder, here, to, destinations[0], certain.lost[command.group]
                )
            )
        )
        # Later iterations can encounter a missing directory even when the
        # first move succeeded. It may be created by the shell before that move.
        uncertain_loop_move = in_loop and not _enterable(to)
        if (
            budget is not None
            and directory_used
            and (uncertain_wrapper or uncertain_eval_move or uncertain_loop_move)
        ):
            budget.fork()
            stayed = state.fork()
            if uncertain_wrapper:
                stayed.move_status[command.group] = command.negated
                state.move_status[command.group] = not command.negated
            successors.append(stayed)
        if tracked_stack:
            state.loop_places.add(command.group)
        pasts[command.group] = (previous_folder, stack)
        certain.move(command, words, back)
        folders[command.group] = destinations[0]
        if destinations != (to,):
            known, moved, maybe = certain.known[command.group]
            if UNKNOWN not in known:
                certain.known[command.group] = (destinations[0], moved, maybe)
            if budget and len(destinations) > 1:
                budget.fork()
                physical = state.fork()
                physical.folders[command.group] = destinations[1]
                if UNKNOWN not in known:
                    physical.certain.known[command.group] = (destinations[1], moved, maybe)
                successors.append(physical)
    elif name == "eval" and depth < 4:
        if budget is not None and in_shell and words[0] == "eval":
            script = _eval_text(words)
            initial = _Place(folder, here, certain.lost[command.group], pasts[group])
            keep_end = directory_used and command.after not in ("&", "|", "|&")
            inner, ends = _steps(
                script,
                folder,
                names,
                depth + 1,
                budget,
                initial,
                keep_end,
                stable_directories,
            )
            if (
                ends
                and initial not in ends
                and command.words[0] == "eval"
                and _LITERAL_CD_SCRIPT.fullmatch(script)
                and _certain_command(command)
                and not initial.lost
                and not any(end.lost or UNKNOWN in end.known for end in ends)
            ):
                successors.pop()
            if uncertain_wrapper:
                state.move_status[command.group] = command.negated
            for end in ends:
                if end != initial:
                    budget.fork()
                    moved = state.fork()
                    moved.move_status.pop(command.group, None)
                    status = (
                        end.move_succeeded
                        if end.move_succeeded is not None
                        else (True if uncertain_wrapper else None)
                    )
                    if status is not None:
                        moved.move_status[command.group] = status != command.negated
                    if end._replace(move_succeeded=None) != initial:
                        moved.folders[command.group], moved.pasts[command.group] = (
                            end.folder,
                            end.past,
                        )
                        moved.certain.land(command, end.known, end.lost)
                    successors.append(moved)
        else:
            inner, _ = _steps(
                " ".join(words[1:]), folder, names, depth + 1, budget, stable_directories=False
            )
    elif name in SHELLS and depth < 4:
        inner = _child_steps(
            _shell_text(command, words),
            inside,
            names,
            depth + 1,
            budget,
            stable_directories,
        )
    for step in inner:
        step.sure = step.sure and this.sure
        if not step.source:
            step.source, step.input = this.source, this.input
        if not step.pipe and not step.output:
            step.pipe, step.output = this.pipe, this.output
    return [this, *inner]


def step_operations(step: Step) -> list[tuple[str, str, str]]:
    """Every ``(mode, path, folder)`` of one command. See ``operations``."""
    found = list(step.writes)
    here, words = step.folder, step.words
    if not words:
        return found
    if os.path.basename(words[0]) == "git" and words[1:2] == ["-C"] and len(words) > 3:
        here, words = os.path.join(here, words[2]), [words[0], *words[3:]]
    return found + [(mode, path, here) for mode, path in _operations(words)]


def operations(
    text: str, cwd: str, root: str | None = None, *, follow_eval: bool = True
) -> list[tuple[str, str, str]]:
    """Every ``(mode, path, folder)`` of ``text``.

    ``mode`` is ``remove``, ``write``, ``append``, ``chmod``, ``chmod-tree`` for
    ``chmod -R``, or ``find:<names>``.
    ``folder`` is where a relative path starts: ``cd`` in the command is followed.
    """
    names = {"ROOT/": root, "CLAUDE_PROJECT_DIR": root} if root else {}
    original = steps(text, cwd, names)
    found = [operation for step in original for operation in step_operations(step)]
    if not follow_eval:
        return found
    if (
        not found
        and not _DYNAMIC_TEXT.search(text)
        and not any(step.words[:2] == ["eval", "--"] for step in original)
    ):
        # A different directory cannot add file operations to the same literal text.
        return found
    alternatives, _ = _steps(text, cwd, names, 0, budget=_EvalBudget())
    possible = [operation for step in alternatives for operation in step_operations(step)]
    possible_set = set(possible)
    kept = [operation for operation in found if operation in possible_set]
    seen = set(kept)
    for operation in possible:
        if operation not in seen:
            seen.add(operation)
            kept.append(operation)
    return kept
