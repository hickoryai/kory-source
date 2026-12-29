"""Stop ``gh`` from publishing a text file that another agent session can write.

Sessions on one machine that all write ``/tmp/body.md`` publish each other's text. So the
text of a pull request, an issue or a comment comes from a folder named after the session,
from a file that ``mktemp`` makes in the same command, or from a checkout.

This does not follow what a shell would do. It accepts the few plain ways to name such a file, and
refuses a command where it cannot be sure of the file. A path is judged as it is before the call
runs, so a call that publishes a file and also holds a program that can replace one is refused.
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import subprocess
from copy import copy

from payload import Payload
from shell_commands import SHELLS, UNKNOWN, Command, _split_string, parse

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
# These run the command in their arguments, some of them in another folder.
_WRAPPERS = {"env", "command", "nohup", "nice", "timeout", "exec", "builtin", "time", "stdbuf"}
_WRAPPERS |= {"setsid"}
# These also change the user, the root folder or the arguments, so no file after them is certain.
_CHANGERS = {"sudo", "doas", "find", "xargs", "parallel"}
_TEXTS = {*SHELLS, "eval"}  # These run a text.
# These can put another file, or a link to one, at a path.
_REPLACERS = {"cp", "install", "link", "ln", "mv", "rename", "rsync"}
_REPLACER = re.compile(rf"(?<![\w.-])(?:{'|'.join(sorted(_REPLACERS))})(?![\w.-])")
_ENV_TEXT = re.compile(r"-[a-zA-Z0]*S|--s[a-z-]*=?")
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
            elif UNKNOWN in name:
                rest.append(UNKNOWN)
        elif word.startswith("-"):
            # Options without a value can stand before it in one word, as in ``-dF file``.
            # After a ``=`` comes the value of such an option, as in ``-d=FALSE``.
            ends, names = letters + UNKNOWN, word.partition("=")[0]
            at = next((i for i, letter in enumerate(names) if i and letter in ends), None)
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
        super().__setitem__(name, value if made else UNKNOWN)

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


def _gh_files(args: list[str], appended: bool = False) -> list[str]:
    """Each file whose text ``gh`` with these arguments publishes.

    ``appended``: another program adds or changes arguments.
    """
    while args and args[0].startswith("-"):  # ``gh -R owner/name pr create``
        args = args[2 if args[0] in ("-R", "--repo") else 1 :]
    group, action = "".join(args[:1]), "".join(args[1:2])
    if appended:
        other = group in _OTHER_GROUPS or group in ("pr", "issue") and action in _OTHER_ACTIONS
        return [] if other else [UNCLEAR]
    if _unknown(group) or UNKNOWN in group:
        return [UNCLEAR]
    if group in ("pr", "issue") and (_unknown(action) or UNKNOWN in action):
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
    if any(map(_unknown, rest)) or any(_BARE in word for word in args):
        named.append(UNCLEAR)
    return [name or UNCLEAR for name in named]


def _is_gh(words: list[str], at: int) -> bool:
    """Whether this word is ``gh``, or an unknown program with arguments like those of ``gh``."""
    unknown = UNKNOWN in words[at] or "$" in words[at]
    return (
        os.path.basename(words[at]) == "gh" or unknown and bool({*words[at + 1 : at + 2]} & _GROUPS)
    )


def _files(command: Command) -> list[tuple[str, bool]]:
    """Each file that a command publishes, and whether ``gh`` runs as the plain command here."""
    words = command.words
    if not words:
        return []
    if _is_gh(words, 0):
        plain = os.path.basename(words[0]) == "gh"
        return [(path, plain) for path in _sent(command, _gh_files(words[1:]))]
    if os.path.basename(words[0]) not in _WRAPPERS | _CHANGERS | _TEXTS:
        return []
    return [(path, False) for path in _wrapped_files(command)]


def _wrapped_files(command: Command, depth: int = 0) -> list[str]:
    """The same for a command that another program runs.

    This does not read the options of that program. Any word that is ``gh`` counts, so a command
    that only prints such words can be refused too.
    """
    words, found = command.words, []
    names = [os.path.basename(word) for word in words]
    starts = [at for at in range(len(words)) if _is_gh(words, at)]
    for at in starts:
        changed = not _CHANGERS.isdisjoint(names[:at])
        files = _gh_files(
            words[at + 1 :], appended=bool({"xargs", "find", "parallel"} & {*names[:at]})
        )
        found += [UNCLEAR for _ in files] if changed else _sent(command, files)
    if depth == 4:
        return found
    before = names[: starts[0]] if starts else names
    text = next((at for at, name in enumerate(before) if name in _TEXTS), None)
    env = before.index("env") if "env" in before[:text] else None
    options = words[env + 1 : len(before) if text is None else text] if env is not None else []
    if any(map(_ENV_TEXT.match, options)):
        # A command inside a text is no plain form, whatever file it names.
        inner = copy(command)
        inner.words = [
            part
            for word in words[env + 1 :]
            for part in _split_string(_ENV_TEXT.sub("", word, count=1))
        ]
        parts = [inner]
    elif text is not None:
        script = " ".join(words[text + 1 :])
        parts = [*parse(script, _Names(script)), *parse(command.stdin, _Names(command.stdin))]
    else:
        return found
    return found + [UNCLEAR for part in parts if _wrapped_files(part, depth + 1)][:1]


def _moves(command: Command) -> bool:
    """Whether a command can change the folder of the shell."""
    name = os.path.basename("".join(command.words[:1]))
    if name in ("builtin", "command"):
        return not _MOVES.isdisjoint(command.words)
    return name in _MOVES or name == "." or UNKNOWN in name


def _replaces(command: Command) -> bool:
    """Whether a command names a program that can replace a file. Which file does not matter."""
    name = os.path.basename("".join(command.words[:1]))
    if name in _WRAPPERS | _CHANGERS | _TEXTS | {"git"}:  # Any word can be the program, or a text.
        return bool(_REPLACER.search("\n".join([*command.words, command.stdin])))
    return name in _REPLACERS


def _sent(command: Command, files: list[str]) -> list[str]:
    """The files, with the one that standard input reads in place of ``-``."""
    if "0" in command.opened and not command.input:  # A text in the command.
        return [path for path in files if path not in _STDIN]
    # A pipe can send any file, so its text is not certain.
    return [(command.input or UNCLEAR) if path in _STDIN else path for path in files]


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
    ids, commands = _ids(payload), parse(text, names, temp_output=names.temp_output)
    moves = any(map(_moves, commands))
    files = [file for command in commands for file in _files(command)]
    if files and any(map(_replaces, commands)):
        return (
            "This check cannot be sure which file `gh` would publish, because the same command also "
            "runs a program such as `cp`, `ln` or `mv`, which can replace that file. Run that "
            f"program in a separate tool call. {_advice(ids)}"
        )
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
