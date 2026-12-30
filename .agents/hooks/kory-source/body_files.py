"""Stop ``gh`` from publishing a text file that another agent session can write.

Sessions on one machine that all write ``/tmp/body.md`` publish each other's text. So the
text of a pull request, an issue or a comment comes from a folder named after the session,
from a file that ``mktemp`` makes in the same command, or from a checkout.

This does not follow what a shell would do. It accepts the few plain ways to name such a file, and
refuses a command where it cannot be sure of the file. A path is judged as it is before the call
runs, so this does not see another program in the call that replaces the file.
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import subprocess
from copy import copy

from payload import Payload
from shell_commands import _ENV_SPLIT, SHELLS, UNKNOWN, Command, _unwrap, parse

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
# The whole path of a file that ``mktemp`` made. If ``mktemp`` does not run or fails, the variable
# is empty, and ``gh`` gets no file. A path in a new folder would then start at the root folder.
_OWN = re.compile(rf"/?{_MADE} ?")
_READ = re.compile(rf"{_MADE}r[0-9]+z")
_BARE = UNKNOWN + "\0"  # A value can become several unquoted words.
_UNCERTAIN_PATH = re.compile(rf"[{UNKNOWN}$`*?\[{{~]")
_STDIN = {"-", "/dev/stdin", "/dev/fd/0"}
FOLDER = "kory-session-"
_ID = re.compile(r"\w[\w.-]*")
# The variables that a path may hold, besides one that holds a file of ``mktemp``.
_KNOWN = ("HOME", "TMPDIR", "KORY_CODE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")
_HEREDOC = re.compile(r"<<-?[ \t]*[\\'\"]?(\w+)['\"]?([^\n]*)\n(?:.*?\n)??[ \t]*\1(?=\s|$)", re.S)
# These can change the folder that a relative path starts in.
_MOVES = {"cd", "pushd", "popd", "chdir", "eval", "source", "trap"}
_GROUPS = {"pr", "issue", "api"}
_PUBLISH = {"create", "new", "edit", "comment", "review", "merge", "revert"}
# These run the command in their arguments, some of them in another folder.
_WRAPPERS = {"env", "command", "nohup", "nice", "timeout", "exec", "builtin", "time", "stdbuf"}
_WRAPPERS |= {"coproc", "setsid"}
# These also change the user, the root folder or the arguments, so no file after them is certain.
_CHANGERS = {"sudo", "doas", "find", "xargs", "parallel"}
_TEXTS = {*SHELLS, "eval"}  # These run a text.
# With arguments that are not certain, only these are known to publish no text.
_OTHER_GROUPS = {
    "auth",
    "cache",
    "label",
    "project",
    "release",
    "repo",
    "run",
    "search",
    "workflow",
}
_OTHER_ACTIONS = {
    "checkout",
    "checks",
    "close",
    "diff",
    "list",
    "ready",
    "reopen",
    "status",
    "view",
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
            elif UNKNOWN in name or _READ.search(name):
                rest.append(UNKNOWN)
        elif word.startswith("-"):
            # Options without a value can stand before it in one word, as in ``-dF file``.
            # After a ``=`` comes the value of such an option, as in ``-d=FALSE``.
            ends, names = letters + UNKNOWN, word.partition("=")[0]
            names = _READ.sub(UNKNOWN, names)
            at = next((i for i, letter in enumerate(names) if i and letter in ends), None)
            if at is not None and names[at] == UNKNOWN:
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
    return word.startswith((UNKNOWN, "$")) or _READ.search(word) is not None


class _Names(dict):
    """The variables with a value that is certain. Every other one is unknown."""

    def __init__(self, text: str, reads: dict[str, list[str]] | None = None):
        super().__init__()
        self.reads = {} if reads is None else reads
        self.text = text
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
        made = _OWN.fullmatch(value) and name not in os.environ and self._settled(name, 1)
        if _READ.search(value):
            super().__setitem__(name, value)
        else:
            super().__setitem__(name, value if made else UNKNOWN)

    def substitution_output(self, text: str, commands: list[Command]) -> str:
        """Keep the source paths when a shell substitution reads a file into a body."""
        if not commands and re.match(r"\s*<(?![<&>(])", text):
            # The shell parser drops input-only commands. Inside a substitution,
            # shells such as Bash use this form to read the file directly.
            commands = parse(f"cat {text}", self, temp_output=self.substitution_output)
        paths = []
        for command in commands:
            words, folder, _, _ = _unwrap(command.words)
            if command.input:
                paths.append(os.path.join(folder, command.input))
            if words and os.path.basename(words[0]) == "cat":
                options = True
                for word in words[1:]:
                    if options and word == "--":
                        options = False
                    elif word != "-" and (not options or not word.startswith("-")):
                        paths.append(os.path.join(folder, word))
        if paths:
            key = f"{_MADE}r{len(self.reads)}z"
            self.reads[key] = [
                UNCLEAR if any(map(_moves, commands)) and not os.path.isabs(path) else path
                for path in paths
            ]
            return key
        return self.temp_output(text, commands)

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
        options, folder, suffix, template = True, None, "", ""
        left = iter(words[1:])
        for word in left:
            if options and word == "--":
                options = False
            elif options and (short := re.fullmatch(r"-q*(?:p(.*))?", word)):
                if short[1] is not None:
                    folder = short[1] or next(left, "")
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
        space = " " if re.search(r"[ \t\n*?\[]", path) else ""
        return f"{'/' if os.path.isabs(path) else ''}{_MADE}{space}"


def _gh_files(args: list[str], reads: dict[str, list[str]], appended: bool = False) -> list[str]:
    """Each file whose text ``gh`` with these arguments publishes.

    ``appended``: another program adds or changes arguments.
    """
    while args and args[0].startswith("-"):  # ``gh -R owner/name pr create``
        if _READ.search(args[0].partition("=")[0]):
            return [UNCLEAR]
        args = args[2 if args[0] in ("-R", "--repo") else 1 :]
    group, action = "".join(args[:1]), "".join(args[1:2])
    if appended:
        other = group in _OTHER_GROUPS or group in ("pr", "issue") and action in _OTHER_ACTIONS
        return [] if other else [UNCLEAR]
    if _unknown(group) or UNKNOWN in group:
        return [UNCLEAR]
    if group in ("pr", "issue") and (_unknown(action) or UNKNOWN in action):
        return [UNCLEAR]
    inline = []
    if group in ("pr", "issue") and action in _PUBLISH:
        options, rest = _options(args[2:], _LETTERS.get(action, _OTHER_LETTERS))
        # The last one counts.
        named = [value for name, value in options if name in ("F", "body-file")][-1:]
        texts = {"b": "body", "body": "body", "subject": "subject"}
        if action == "merge":
            texts["t"] = "subject"
        elif action in ("create", "new", "edit", "revert"):
            texts.update({"t": "title", "title": "title"})
        inline = list({texts[name]: value for name, value in options if name in texts}.values())
    elif group == "api":
        options, rest = _options(args[1:], _LETTERS["api"])
        named = [value for name, value in options if name == "input"][-1:]
        inline = [value for name, value in options if name in ("f", "F", "raw-field", "field")]
        for name, field in options:
            if name not in ("F", "field"):
                continue
            key, _, value = field.partition("=")
            # A typed field can open a second file when the expanded value begins with @.
            if (
                UNKNOWN in key
                or _READ.search(key)
                or value.startswith((UNKNOWN, "$"))
                or _READ.match(value)
            ):
                named.append(UNCLEAR)
            elif value.startswith("@"):
                named.append(value[1:])
    else:
        return []
    # An unknown word can be an option that names a file, or become several words.
    if any(map(_unknown, rest)) or any(_BARE in word for word in args):
        named.append(UNCLEAR)
    named.extend(path for value in inline for key in _READ.findall(value) for path in reads[key])
    return [name if name and not _READ.search(name) else UNCLEAR for name in named]


def _is_gh(words: list[str], at: int) -> bool:
    """Whether this word is ``gh``, or an unknown program with arguments like those of ``gh``."""
    unknown = UNKNOWN in words[at] or "$" in words[at] or _READ.search(words[at])
    return (
        os.path.basename(words[at]) == "gh" or unknown and bool({*words[at + 1 : at + 2]} & _GROUPS)
    )


def _files(command: Command, names: _Names) -> list[tuple[str, bool]]:
    """Each file that a command publishes, and whether ``gh`` runs as the plain command here."""
    words = command.words
    if not words:
        return []
    if _is_gh(words, 0):
        plain = os.path.basename(words[0]) == "gh"
        return [(path, plain) for path in _sent(command, _gh_files(words[1:], names.reads))]
    # An option comes first after a keyword of the shell, as in ``time -p gh``.
    runs = os.path.basename(words[0]) in _WRAPPERS | _CHANGERS | _TEXTS or words[0][0:1] == "-"
    if not runs:
        return []
    return [(path, False) for path in _wrapped_files(command, names.reads)]


def _wrapped_files(command: Command, reads: dict[str, list[str]], depth: int = 0) -> list[str]:
    """The same for a command that another program runs.

    This does not read the options of that program. Any word that is ``gh`` counts, so a command
    that only prints such words can be refused too.
    """
    words, found = command.words, []
    names = [os.path.basename(word) for word in words]
    starts = [at for at in range(len(words)) if _is_gh(words, at)]
    before = names[: starts[0]] if starts else names
    env = next((at for at, name in enumerate(before) if name == "env"), None)
    if (
        depth < 4
        and env is not None
        and set(before[:env]).isdisjoint(_TEXTS | _CHANGERS)
        and any(_ENV_SPLIT.fullmatch(word) for word in words[env + 1 : len(before)])
    ):
        # Reuse the shell guard's env parser. The split string can change which command
        # runs and what it reads, so keep the same conservative result as shell scripts.
        inner = copy(command)
        inner.words, _, _, _ = _unwrap(words[env:])
        if _wrapped_files(inner, reads, depth + 1):
            return [UNCLEAR]
    for at in starts:
        changed = not _CHANGERS.isdisjoint(names[:at])
        files = _gh_files(
            words[at + 1 :], reads, appended=bool({"xargs", "find", "parallel"} & {*names[:at]})
        )
        found += [UNCLEAR for _ in files] if changed else _sent(command, files)
    if depth == 4:
        return found
    before = names[: starts[0]] if starts else names
    text = next((at for at, name in enumerate(before) if name in _TEXTS), None)
    if text is not None:
        script = " ".join(words[text + 1 :])
        for source in (script, command.stdin):
            scope = _Names(source, reads)
            parts = parse(source, scope, temp_output=scope.substitution_output)
            if any(_wrapped_files(part, reads, depth + 1) for part in parts):
                return [*found, UNCLEAR]
    return found


def _moves(command: Command) -> bool:
    """Whether a command can change the folder of the shell. Any word counts, but not those of
    ``gh``, such as a title."""
    name = os.path.basename("".join(command.words[:1]))
    if name == "gh":
        return False
    sources = name == "." or "." in command.words and (name in _WRAPPERS or name[:1] == "-")
    return sources or UNKNOWN in name or _unknown(name) or not _MOVES.isdisjoint(command.words)


def _sent(command: Command, files: list[str]) -> list[str]:
    """The files, with the one that standard input reads in place of ``-``.

    Only one plain redirect on the command itself counts, a file or a text. A pipe, the input of a
    group around it, or anything with a descriptor can send any file.
    """
    given = UNCLEAR
    if command.before not in ("|", "|&"):  # Zsh reads a pipe and a redirect, one after the other.
        if command.inputs == ["<"]:
            given = command.input or UNCLEAR
        elif len(command.inputs) == 1 and command.inputs[0] in ("<<", "<<-", "<<<"):
            given = ""
    return [path for name in files if (path := given if name in _STDIN else name)]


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
    ids, commands = _ids(payload), parse(text, names, temp_output=names.substitution_output)
    moves = any(map(_moves, commands))
    files = [file for command in commands for file in _files(command, names)]
    for path, plain in files:
        # A relative path needs a folder that nothing in this command changes.
        settled = os.path.isabs(path) or plain and not moves
        own = _OWN.fullmatch(path)
        if not settled or _UNCERTAIN_PATH.search(path) or (_MADE in path and not own):
            return (
                "This check cannot be sure which file `gh` would publish, so it refuses the "
                "command. Run `gh` directly, not through `sudo`, `xargs`, `eval` or `bash -c`, "
                "and do not send it text through a pipe. Write "
                "out the full path of the file and any number or option. Put quotes "
                f"around other variables. {_advice(ids)}"
            )
        if not own and (full := _shared(path, payload.command_cwd or root, ids)):
            return (
                f"`gh` would publish the text of {full}, a file that other agent sessions on "
                f"this machine can write too. {_advice(ids)}"
            )
    return None
