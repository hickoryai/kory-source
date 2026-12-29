"""Stop ``gh`` from publishing a text file that another agent session can write.

Sessions on one machine that all write ``/tmp/body.md`` publish each other's text. So the
text of a pull request, an issue or a comment comes from a folder named after the session,
from a file that ``mktemp`` makes in the same command, or from a checkout.

This does not follow what a shell would do. It accepts the few plain ways to name such a file, and
refuses a command where it cannot be sure of the file.
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import subprocess
from collections.abc import Iterator
from copy import copy

from payload import Payload
from shell_commands import SHELLS, UNKNOWN, Command, _operations, _unwrap, parse

# The options that take a value, by command, so that a value is never read as an option.
_LETTERS = {"review": "bFR", "comment": "bFR", "merge": "AbFtR", "api": "FHXfpqt"}
_OTHER_LETTERS = "aBbFHlmprtTR"
_NAMES = {
    *("assignee", "attach", "author-email", "base", "blocked-by", "blocking", "body", "body-file"),
    *("head", "label", "match-head-commit", "milestone", "parent", "project", "recover", "repo"),
    *("reviewer", "subject", "template", "title", "type"),
    *("cache", "field", "header", "hostname", "input", "jq", "method", "preview", "raw-field"),
    *(f"add-{name}" for name in ("assignee", "label", "project", "reviewer")),
    *(f"add-{name}" for name in ("blocked-by", "blocking", "sub-issue")),
    *(f"remove-{name}" for name in ("assignee", "label", "project", "reviewer")),
    *(f"remove-{name}" for name in ("blocked-by", "blocking", "sub-issue")),
}
# Marks a path that ``mktemp`` makes in this command. It is new in each run of the hook, so no
# path that is written out can hold it.
_MADE = secrets.token_hex(16)
# A file that ``mktemp`` made, or a file right in the folder that it made. If the command skips
# ``mktemp``, the variable is empty, and such a path names nothing that a session can write.
_MADE_PATH = rf"(?P<temp>/?{_MADE}\d+(?P<kind>[fd]) ?)"
_OWN = re.compile(rf"{_MADE_PATH}(?:/(?P<child>(?!\.\.?$)[^/]+))?")
_BARE = UNKNOWN + "\0"  # A value can become several unquoted words.
_UNCERTAIN_PATH = re.compile(rf"[{UNKNOWN}$`*?\[{{~]")
_STDIN = {"-", "/dev/stdin", "/dev/fd/0"}
FOLDER = "kory-session-"
_ID = re.compile(r"\w[\w.-]*")
# The variables that a path may hold, besides one that holds a file of ``mktemp``.
_KNOWN = ("HOME", "TMPDIR", "KORY_CODE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")
_HEREDOC = re.compile(r"<<-?[ \t]*[\\'\"]?(\w+)['\"]?([^\n]*)\n(?:.*?\n)??[ \t]*\1(?=\s|$)", re.S)
# These can change the folder that a relative path starts in.
_MOVES = {"cd", "pushd", "popd", "chdir", "eval", "source"}
_GROUPS = {"pr", "issue", "api"}
_PUBLISH = {"create", "new", "edit", "comment", "review", "merge"}
_REPLACES_PATH = {"ln", "mv", "cp", "install", "rsync"}
_GIT_VALUES = {
    "-c",
    "--config-env",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--attr-source",
}
UNCLEAR = "?"  # In place of a path: some file, but which one is not clear.


def _ids(payload: Payload) -> list[str]:
    """The names of this session. Every client sends one, and Kory Code has its own."""
    found = (os.environ.get("KORY_CODE_SESSION_ID", ""), payload.session)
    return [name for name in dict.fromkeys(found) if _ID.fullmatch(name)]


def _options(args: list[str], letters: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Each option that takes a value, with that value, as ``gh`` reads them, and the other words.

    An option with an unknown name is one of the other words.
    """
    found, rest, left = [], [], iter(args)
    for word in left:
        if word == "--":
            break
        if word.startswith("--"):
            name, equals, value = word[2:].partition("=")
            if name in _NAMES:
                found.append((name, value if equals else next(left, "")))
            elif UNKNOWN in name:
                rest.append(UNKNOWN)
        elif word.startswith("-"):
            # Options without a value can stand before it in one word, as in ``-dF file``.
            ends = letters + UNKNOWN
            at = next((i for i, letter in enumerate(word) if i and letter in ends), None)
            if at is not None and word[at] == UNKNOWN:
                rest.append(UNKNOWN)
            elif at is not None:
                value = word[at + 1 :]
                if len(value) > 1 and value.startswith("="):  # ``gh`` keeps a lone ``=``.
                    value = value[1:]
                found.append((word[at], value or next(left, "")))
        else:
            rest.append(word)
    return found, rest


def _unknown(word: str) -> bool:
    return word.startswith((UNKNOWN, "$"))


class _Names(dict):
    """The variables with a value that is certain. Every other one is unknown."""

    def __init__(self, text: str):
        super().__init__()
        self.text = text
        self.locations: dict[str, str] = {}
        for name in _KNOWN:
            value = os.environ.get(name, "")
            if name == "TMPDIR" and not re.search(r"\$\{?TMPDIR(?!:-/tmp\})", text):
                value = value or "/tmp"  # The text reads it only as ``${TMPDIR:-/tmp}``.
            if value and self._settled(name, 0):
                super().__setitem__(name, value)
        super().__setitem__("BARE/", _BARE)

    def _settled(self, name: str, times: int) -> bool:
        """Whether the text names the variable, other than to read it, only so many times.

        Any other mention may set it, as in ``read name``. A change on reading, as in
        ``${name%/*}``, gives another path.
        """
        reads = self.text.replace("${TMPDIR:-/tmp}", "")
        changed = re.search(rf"\$\{{\W*{name}[^\w}}]", reads)
        if changed:
            return False
        named = re.compile(rf"(?<![\w$%./-])(?<!\$\{{){name}(?!\w)")
        if len(named.findall(self.text)) <= times:
            return True
        # The words of a heredoc set nothing.
        return len(named.findall(_HEREDOC.sub(r" \2\n", self.text))) <= times

    def __setitem__(self, name: str, value: str) -> None:
        # If the command skips this step, a value from the environment stays.
        value = value.removesuffix(_BARE)
        made = value in self.locations and name not in os.environ and self._settled(name, 1)
        super().__setitem__(name, value if made else UNKNOWN)

    def temp_location(self, value: str) -> str | None:
        """The known parent and a unique filename for comparison, without losing a literal child."""
        match = _OWN.fullmatch(value)
        if not match or not (location := self.locations.get(match["temp"])):
            return None
        return os.path.join(location, match["child"]) if match["child"] else location

    def temp_output(self, text: str, commands: list[Command]) -> str:
        """Mark only stdout from a single literal, file-creating mktemp."""
        if len(commands) != 1:
            return UNKNOWN
        (command,) = commands
        words = command.words
        if words[:1] != ["mktemp"] or command.redirected:
            return UNKNOWN
        try:
            if shlex.split(text, comments=True) != words:
                return UNKNOWN
        except ValueError:
            return UNKNOWN
        options, folder, suffix, template, kind = True, None, "", "", "f"
        left = iter(words[1:])
        for word in left:
            if options and word == "--":
                options = False
            elif options and (short := re.fullmatch(r"-([dq]*)(?:p(.*))?", word)):
                if "d" in short[1]:
                    kind = "d"
                if short[2] is not None:
                    folder = short[2] or next(left, "")
            elif options and word == "--directory":
                kind = "d"
            elif options and word == "--quiet":
                continue
            elif options and (word == "--tmpdir" or word.startswith("--tmpdir=")):
                folder = word.partition("=")[2] or self.get("TMPDIR", "")
            elif options and (word == "--suffix" or word.startswith("--suffix=")):
                suffix = word.partition("=")[2] if "=" in word else next(left, "")
            elif template or (options and word.startswith("-")) or not re.search(r"X{3,}$", word):
                return UNKNOWN
            else:
                template = word
        if not template and folder is None:
            folder = self.get("TMPDIR", "")
        if (
            folder == ""
            or "/" in suffix
            or any(UNKNOWN in part for part in (folder or "", suffix, template))
        ):
            return UNKNOWN
        path = os.path.join(folder or "", template or "tmp.XXXXXXXXXX") + suffix
        parent = os.path.dirname(path)
        if _UNCERTAIN_PATH.search(parent):
            return UNKNOWN
        # Shell field splitting and globbing still matter when the result is unquoted.
        tag = f"{_MADE}{len(self.locations)}{kind}"
        marker = ("/" if os.path.isabs(path) else "") + tag
        if re.search(r"[ \t\n*?\[]", path):
            marker += " "
        self.locations[marker] = os.path.join(parent, tag)
        return marker


def _gh_files(args: list[str], appended: bool = False) -> list[str]:
    """Each file whose text ``gh`` with these arguments publishes."""
    while args and args[0].startswith("-"):  # ``gh -R owner/name pr create``
        args = args[2 if args[0] in ("-R", "--repo") else 1 :]
    group, action = "".join(args[:1]), "".join(args[1:2])
    if _unknown(group) or UNKNOWN in group or (appended and not group):
        return [UNCLEAR]
    if group in ("pr", "issue") and (
        _unknown(action) or UNKNOWN in action or appended and not action
    ):
        return [UNCLEAR]
    if group in ("pr", "issue") and action in _PUBLISH:
        options, rest = _options(args[2:], _LETTERS.get(action, _OTHER_LETTERS))
        # The last one counts.
        named = [value for name, value in options if name in ("F", "body-file")][-1:]
    elif group == "api":
        options, rest = _options(args[1:], _LETTERS["api"])
        named = [value for name, value in options if name == "input"][-1:]
        for field in [value for name, value in options if name in ("F", "field")]:
            key, _, value = field.partition("=")
            if value.startswith("@"):
                named.append(value[1:])
            elif UNKNOWN in key or _unknown(value):
                named.append(UNCLEAR)
    else:
        return []
    # An unknown word can be an option that names a file, or become several words.
    if appended or any(map(_unknown, rest)) or any(_BARE in word for word in args):
        named.append(UNCLEAR)
    return [name or UNCLEAR for name in named]


def _find_command(option: str, tail: Iterator[str]) -> list[str]:
    """The command that ``find`` runs for this option. Only after ``{}`` does a ``+`` end it."""
    words: list[str] = []
    for word in tail:
        many = word == "+" and words[-1:] == ["{}"] and option in ("-exec", "-execdir")
        if word == ";" or many:
            break
        words.append(word)
    return [word.replace("{}", UNKNOWN) for word in words]


def _files(command: Command, depth: int = 0) -> list[tuple[str, bool]]:
    """Each file that a command publishes, and whether ``gh`` runs as the plain command here."""
    words = command.words
    if not words:
        return []
    seen: set[str] = set()
    words, _, _, _ = _unwrap(words, seen=seen)
    if not words:
        return []
    name = os.path.basename(words[0])
    split = "env -S" in seen
    if depth < 4 and name == "find":
        found = []
        tail = iter(words[1:])
        for word in tail:
            if word in ("-exec", "-execdir", "-ok", "-okdir"):
                child = copy(command)
                child.words = _find_command(word, tail)
                found.extend(
                    (UNCLEAR if split else path, False) for path, _ in _files(child, depth + 1)
                )
        return found
    plain = not seen
    if name == "gh" or UNKNOWN in name or "$" in name:
        found = []
        args = _gh_files(words[1:], appended="xargs" in seen)
        for path in args if name == "gh" or {*words[1:2]} & _GROUPS else []:
            if split:
                path = UNCLEAR
            if path in _STDIN:
                if command.source and not command.input:
                    continue  # A pipe or a text in the command. This check does not follow it.
                path = command.input or UNCLEAR
            found.append((path, plain and name == "gh"))
        return found
    if not (name in SHELLS or name == "eval") or depth == 4:
        return []
    # A command inside a text is no plain form, whatever file it names.
    script = " ".join(words[1:])
    inner = [*parse(script, _Names(script)), *parse(command.stdin, _Names(command.stdin))]
    inner = [part for part in inner if not (part.words and part.words[0].startswith("-"))] + [
        _without_options(part) for part in inner if part.words and part.words[0].startswith("-")
    ]
    return [(UNCLEAR, False) for part in inner if _files(part, depth + 1)][:1]


def _without_options(command: Command) -> Command:
    """The command after the options of the shell that runs it, as in ``-c gh pr create``."""
    while command.words and command.words[0].startswith("-"):
        command.words = command.words[1:]
    return command


def _in_checkout(full: str) -> bool:
    folder = os.path.dirname(full)
    while not os.path.isdir(folder) and folder != os.path.dirname(folder):
        folder = os.path.dirname(folder)
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "-C", folder, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            env=env,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def _git_command(words: list[str], folder: str) -> tuple[list[str], str]:
    """Find the Git subcommand and the directory selected by its global options."""
    left = iter(words[1:])
    for option in left:
        if option == "-C" or option.startswith("-C"):
            path = option[2:] or next(left, "")
            folder = os.path.join(folder, path)
        elif option in _GIT_VALUES:
            next(left, None)
            if option == "--work-tree":
                folder = UNKNOWN
        elif option.startswith("--work-tree="):
            folder = UNKNOWN
        elif not option.startswith("-"):
            return [words[0], option, *left], folder
    return [], folder


def _path_changes(command: Command, folder: str, moves: bool, names: _Names) -> list[str]:
    words, inside, _, _ = _unwrap(command.words, folder, seen=set())
    if not words:
        return []
    name = os.path.basename(words[0])
    if name == "git":
        words, inside = _git_command(words, inside)
    if name not in _REPLACES_PATH and not (name == "git" and words[1:2] == ["mv"]):
        return []
    targets = [names.temp_location(target) or target for _, target in _operations(words)]
    return [
        UNKNOWN
        if moves and (inside != folder or not os.path.isabs(target))
        else os.path.join(inside, target)
        for target in targets or [UNKNOWN]
    ]


def _may_change(full: str, changes: list[str]) -> bool:
    """Check the lexical path and the current target of each of its components."""
    if not changes:
        return False
    while full != os.path.dirname(full):
        paths = {os.path.normpath(full), os.path.realpath(full)}
        if any(
            _UNCERTAIN_PATH.search(change)
            or paths.intersection((os.path.normpath(change), os.path.realpath(change)))
            for change in changes
        ):
            return True
        full = os.path.dirname(full)
    return False


def _overlaps(command: Command, later: Command) -> bool:
    """Whether a later command can run before this one is done.

    It can when this one is in a background job that the later one is outside of, or when both are
    in one pipeline, in different stages. Commands in one job or stage run in order.
    """
    return bool(command.jobs - later.jobs) or any(
        later.stages.get(pipeline, stage) != stage for pipeline, stage in command.stages.items()
    )


def _shared(path: str, folder: str, ids: list[str]) -> str | None:
    """The full path of a file that is not this session's own. None if it is."""
    full = os.path.realpath(os.path.join(folder, path))
    folders = os.path.dirname(full).split(os.sep)
    if any(name in folders or f"{FOLDER}{name}" in folders for name in ids):
        return None
    return None if _in_checkout(full) else full


def _advice(ids: list[str]) -> str:
    if not ids:
        return (
            "Make the file in the same command instead: `f=$(mktemp)`, write the text to "
            '"$f", then pass `--body-file "$f"`.'
        )
    temp = os.path.join(os.environ.get("TMPDIR") or "/tmp", f"{FOLDER}{ids[0]}")
    return (
        f"Use this session's own folder instead: `mkdir -p {shlex.quote(temp)}`, "
        f"write the text again to `{shlex.quote(os.path.join(temp, 'body.md'))}` and pass that path. "
        "Do not copy the shared file: it may already hold "
        "another session's text."
    )


def check(payload: Payload, root: str) -> str | None:
    """Why this tool call must not run, or None."""
    text = payload.command
    if not text or text.startswith("*** Begin Patch"):
        return None
    names = _Names(text)
    ids, commands = _ids(payload), parse(text, names, temp_output=names.temp_output)
    folder = payload.command_cwd or root
    moves = any(_MOVES & {*part.words} or part.words[:1] == ["."] for part in commands)
    replacements = [_path_changes(command, folder, moves, names) for command in commands]
    changes: list[str] = []
    for index, command in enumerate(commands):
        files = _files(command)
        later = [
            path
            for at in range(index + 1, len(commands) if files else 0)
            if _overlaps(command, commands[at])
            for path in replacements[at]
        ]
        for path, plain in files:
            # A relative path needs a folder that nothing in this command changes.
            settled = os.path.isabs(path) or plain and not moves
            location = names.temp_location(path)
            full = os.path.join(folder, location or path)
            made = _OWN.fullmatch(path)
            safe_temp = location and made and (made["kind"] == "d" or not made["child"])
            if (
                not settled
                or _UNCERTAIN_PATH.search(path)
                or _may_change(full, changes + later)
                or (_MADE in path and not safe_temp)
            ):
                return (
                    "This check cannot be sure which file `gh` would publish, so it refuses the "
                    "command. Run `gh` directly, not through `eval`, `env -S` or `bash -c`, and "
                    f"write out the full path of the file and any number or option. Put quotes around "
                    f"other variables. {_advice(ids)}"
                )
            if not safe_temp and (full := _shared(path, folder, ids)):
                return (
                    f"`gh` would publish the text of {full}, a file that other agent sessions on "
                    f"this machine can write too. {_advice(ids)}"
                )
        changes.extend(replacements[index])
    return None
