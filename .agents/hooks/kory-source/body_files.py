"""Stop ``gh`` from publishing a text file that another agent session can write.

Sessions on one machine that all write ``/tmp/body.md`` publish each other's text. So the
text of a pull request, an issue or a comment comes from a folder named after the session,
from a file that ``mktemp`` makes in the same command, or from a checkout.
"""

from __future__ import annotations

import os
import re

from payload import Payload
from shell_commands import UNKNOWN, Step, steps

_BODY = re.compile(r"--body-file(?:=(?P<long>.*))?|-[a-zA-EG-Z]*F(?P<short>.*)", re.S)
_FIELD = re.compile(r"(?:--field(?:=(?P<long>.*))?|-F(?P<short>.*))", re.S)
_STDIN = {"-", "/dev/stdin", "/dev/fd/0"}
_ID = re.compile(r"\w[\w.-]*")


def _ids(payload: Payload) -> list[str]:
    """The names of this session. Every client sends one, and Kory Code has its own."""
    found = (os.environ.get("KORY_CODE_SESSION_ID", ""), payload.session)
    return [name for name in dict.fromkeys(found) if _ID.fullmatch(name)]


def _values(args: list[str], option: re.Pattern[str]) -> list[str]:
    found = []
    for at, word in enumerate(args):
        if match := option.fullmatch(word):
            value = match["long"] if match["long"] is not None else match["short"]
            found.append(value or "".join(args[at + 1 : at + 2]))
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
        named = _values(args[1:], _BODY)
    elif args[:1] == ["api"]:
        fields = _values(args[1:], _FIELD)
        named = [field[len("body=@") :] for field in fields if field.startswith("body=@")]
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
    for part in full.split(os.sep):
        # ``mktemp`` stands for the new name that ``$(mktemp)`` prints. See ``made``.
        if part == "mktemp" or "XXX" in part:
            return None
        if any(re.search(rf"(?<![^\W_]){re.escape(name)}(?![^\W_])", part) for name in ids):
            return None
    return None if _in_checkout(full) else full


def _advice(ids: list[str]) -> str:
    if not ids:
        return (
            "Make the file in the same command instead: `f=$(mktemp)`, write the text to "
            '"$f", then pass `--body-file "$f"`.'
        )
    temp = os.path.join(os.environ.get("TMPDIR") or "/tmp", f"kory-session-{ids[0]}")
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
    for step in steps(command, payload.command_cwd or root, {**names, "ROOT/": root}):
        for path, folder in _files(step):
            if full := _shared(path, folder, ids):
                shown = full.replace(UNKNOWN, "...")
                return (
                    f"`gh` would publish the text of {shown}, a file that other agent sessions on "
                    f"this machine can write too. {_advice(ids)}"
                )
    return None
