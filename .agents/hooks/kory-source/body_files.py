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

from payload import Payload
from shell_commands import SHELLS, UNKNOWN, Command, parse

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
_OWN = re.compile(rf"/{_MADE}(?:/(?!\.\.?$)[^/]+)?")
_BARE = UNKNOWN + "\0"  # An unknown value without quotes. It can become several words.
_STDIN = {"-", "/dev/stdin", "/dev/fd/0"}
FOLDER = "kory-session-"
_ID = re.compile(r"\w[\w.-]*")
# The variables that a path may hold, besides one that holds a file of ``mktemp``.
_KNOWN = ("HOME", "TMPDIR", "KORY_CODE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")
_HEREDOC = re.compile(r"<<-?[ \t]*[\\'\"]?(\w+)['\"]?([^\n]*)\n(?:.*?\n)??[ \t]*\1(?=\s|$)", re.S)
# These run the command in their arguments, some of them in another folder.
_WRAPPERS = {"sudo", "env", "command", "nohup", "nice", "timeout", "exec", "builtin", "xargs"}
_WRAPPERS |= {"time", "stdbuf", "setsid", "doas", "find"}
_ENV_TEXT = re.compile(r"-[a-zA-Z0]*S|--s[a-z-]*=?")
# These can change the folder that a relative path starts in.
_MOVES = {"cd", "pushd", "popd", "chdir", "eval", "source"}
_GROUPS = {"pr", "issue", "api"}
_PUBLISH = {"create", "new", "edit", "comment", "review", "merge"}
_MAY_PUBLISH = re.compile(r"gh|--body-file|\b(?:pr|issue|api)\b")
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
        for name in _KNOWN:
            value = os.environ.get(name, "")
            if name == "TMPDIR" and not re.search(r"\$\{?TMPDIR(?!:-/tmp\})", text):
                value = value or "/tmp"  # The text reads it only as ``${TMPDIR:-/tmp}``.
            if value and self._settled(name, 0):
                super().__setitem__(name, value)
        super().__setitem__("MADE/", _MADE)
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
        made = value.endswith(_MADE) and name not in os.environ and self._settled(name, 1)
        super().__setitem__(name, f"/{_MADE}" if made else UNKNOWN)


def _gh_files(args: list[str]) -> list[str]:
    """Each file whose text ``gh`` with these arguments publishes."""
    while args and args[0].startswith("-"):  # ``gh -R owner/name pr create``
        args = args[2 if args[0] in ("-R", "--repo") else 1 :]
    group, action = "".join(args[:1]), "".join(args[1:2])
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


def _files(command: Command, depth: int = 0) -> list[tuple[str, bool]]:
    """Each file that a command publishes, and whether ``gh`` runs as the plain command here."""
    words = command.words
    if not words:
        return []
    name, plain, piped = os.path.basename(words[0]), True, words[0] == "xargs"
    script = ""
    if name in _WRAPPERS:
        at = next((i for i, word in enumerate(words) if os.path.basename(word) == "gh"), None)
        if at is not None:
            words, name, plain = words[at:], "gh", False
        elif any(_ENV_TEXT.match(word) for word in words[1:]) or {*words} & {"eval", *SHELLS}:
            script = " ".join(_ENV_TEXT.sub(" ", word, count=1) for word in words[1:])
    elif name in SHELLS or name == "eval":
        script = " ".join(words[1:])
    if name == "gh" or UNKNOWN in name or "$" in name:  # An unknown program may be ``gh``.
        found = []
        for path in _gh_files(words[1:]) if name == "gh" or {*words[1:2]} & _GROUPS else []:
            if path in _STDIN:
                if command.source and not command.input:
                    continue  # A pipe or a text in the command. This check does not follow it.
                path = command.input or UNCLEAR
            found.append((path, plain and name == "gh"))
        if piped and _PUBLISH & {*words[2:3]}:  # ``xargs`` adds arguments.
            found.append((UNCLEAR, False))
        return found
    if not (script or name in SHELLS) or depth == 4:
        return []
    # A command inside a text is no plain form, whatever file it names.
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
    while folder != os.path.dirname(folder):
        if os.path.exists(os.path.join(folder, ".git")):
            return True
        folder = os.path.dirname(folder)
    return False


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
        f"Use this session's own folder instead: `mkdir -p '{temp}'`, write the text again to "
        f"`{temp}/body.md` and pass that path. Do not copy the shared file: it may already hold "
        "another session's text."
    )


def check(payload: Payload, root: str) -> str | None:
    """Why this tool call must not run, or None."""
    text = payload.command
    if not text or text.startswith("*** Begin Patch"):
        return None
    if not _MAY_PUBLISH.search(text):
        return None
    ids, commands = _ids(payload), parse(text, _Names(text))
    moves = any(_MOVES & {*part.words} or part.words[:1] == ["."] for part in commands)
    for command in commands:
        for path, plain in _files(command):
            if _OWN.fullmatch(path):
                continue
            # A relative path needs a folder that nothing in this command changes.
            settled = os.path.isabs(path) or plain and not moves
            if (
                not settled
                or path == UNCLEAR
                or _MADE in path
                or re.search(rf"[{UNKNOWN}$`*?\[{{~]", path)
            ):
                return (
                    "This check cannot be sure which file `gh` would publish, so it refuses the "
                    "command. Run `gh` directly, not through `eval`, `env -S` or `bash -c`, and "
                    f"write out the full path of the file and any number or option. Put quotes around "
                    f"other variables. {_advice(ids)}"
                )
            if full := _shared(path, payload.command_cwd or root, ids):
                return (
                    f"`gh` would publish the text of {full}, a file that other agent sessions on "
                    f"this machine can write too. {_advice(ids)}"
                )
    return None
