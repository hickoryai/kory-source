"""Stop ``gh`` from publishing a text file that another agent session can write.

Sessions on one machine that all write ``/tmp/body.md`` publish each other's text. So the
text of a pull request, an issue or a comment comes from a folder named after the session,
from a file that ``mktemp`` makes in the same command, or from a checkout.
"""

from __future__ import annotations

import os
import re
import secrets

from payload import Payload
from shell_commands import UNKNOWN, Step, steps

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
_STDIN = {"-", "/dev/stdin", "/dev/fd/0"}
FOLDER = "kory-session-"
_ID = re.compile(r"\w[\w.-]*")


def _ids(payload: Payload) -> list[str]:
    """The names of this session. Every client sends one, and Kory Code has its own."""
    found = (os.environ.get("KORY_CODE_SESSION_ID", ""), payload.session)
    return [name for name in dict.fromkeys(found) if _ID.fullmatch(name)]


def _options(args: list[str], letters: str) -> list[tuple[str, str]]:
    """Each option that takes a value, with that value, as ``gh`` reads them."""
    found, left = [], iter(args)
    for word in left:
        if word == "--":
            break
        if word.startswith("--"):
            name, equals, value = word[2:].partition("=")
            if name in _NAMES:
                found.append((name, value if equals else next(left, "")))
        elif word.startswith("-"):
            # Options without a value can stand before it in one word, as in ``-dF file``.
            at = next((i for i, letter in enumerate(word) if i and letter in letters), None)
            if at is not None:
                value = word[at + 1 :]
                if len(value) > 1 and value.startswith("="):  # ``gh`` keeps a lone ``=``.
                    value = value[1:]
                found.append((word[at], value or next(left, "")))
    return found


def _files(step: Step) -> list[tuple[str, str]]:
    """Each file whose text this command publishes, with the folder a relative path starts in."""
    words = step.words
    if not words or os.path.basename(words[0]) != "gh":
        return []
    args = words[1:]
    while args and args[0].startswith("-"):  # ``gh -R owner/name pr create``
        args = args[2 if args[0] in ("-R", "--repo") else 1 :]
    if args[:1] in (["pr"], ["issue"]):
        letters = _LETTERS.get("".join(args[1:2]), _OTHER_LETTERS)
        # The last one counts.
        named = [v for name, v in _options(args[1:], letters) if name in ("F", "body-file")][-1:]
    elif args[:1] == ["api"]:
        options = _options(args[1:], _LETTERS["api"])
        named = [value for name, value in options if name == "input"][-1:]
        fields = [value for name, value in options if name in ("F", "field")]
        named += [field[len("body=@") :] for field in fields if field.startswith("body=@")]
    else:
        return []
    return [step.input if name in _STDIN else (name, step.folder) for name in named]


def _in_checkout(full: str) -> bool:
    folder = os.path.dirname(full)
    while folder != os.path.dirname(folder):
        if os.path.exists(os.path.join(folder, ".git")):
            return True
        folder = os.path.dirname(folder)
    return False


def _shared(path: str, folder: str, ids: list[str]) -> str | None:
    """The full path of a file that is not this session's own. None if it is, or is not known."""
    path = os.path.expanduser(path)
    full = path if path.startswith(UNKNOWN) else os.path.join(folder, path)
    if not path or full.startswith(UNKNOWN):
        return None
    full = os.path.realpath(full)
    folders = os.path.dirname(full).split(os.sep)
    if _MADE in full or any(name in folders or f"{FOLDER}{name}" in folders for name in ids):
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
    command = payload.command
    if not command or "gh" not in command or command.startswith("*** Begin Patch"):
        return None
    ids = _ids(payload)
    names = {name: value for name, value in os.environ.items() if value}
    names |= {"ROOT/": root, "MADE/": _MADE}
    for step in steps(command, payload.command_cwd or root, names):
        for path, folder in _files(step):
            if full := _shared(path, folder, ids):
                shown = full.replace(UNKNOWN, "...")
                return (
                    f"`gh` would publish the text of {shown}, a file that other agent sessions on "
                    f"this machine can write too. {_advice(ids)}"
                )
    return None
