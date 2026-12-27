"""Tell an agent that it changes the installed Kory Source files in place. It stops nothing.

A change made in an installed copy is lost at the next install, and it can turn
a check off without anyone noticing. In the Kory Source repository the same
files are the originals, so nothing here applies.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

import install_state as state
from payload import Edit, Payload
from shell_commands import UNKNOWN, EvalDirectoryLimit, operations

ADVICE = (
    "Kory Source installs this. Change the original in the Kory Source repository instead, then "
    f"run its `{state.INSTALLER} --target <this repository>`. A change made here is lost then."
)
_GLOB = re.compile(r"[*?\[]")


def _braces(path: str) -> list[str]:
    found = re.search(r"\{([^{}]*,[^{}]*)\}", path)
    if not found:
        return [path]
    head, tail = path[: found.start()], path[found.end() :]
    return [full for part in found.group(1).split(",") for full in _braces(head + part + tail)]


def _fits(name: str, pattern: str) -> bool:
    # As in the shell, a pattern matches a name that starts with a dot only if it has the dot too.
    return fnmatch.fnmatchcase(name, pattern) and (name[:1] != "." or pattern[:1] == ".")


def _covers(folder: list[str], path: list[str]) -> bool:
    """Whether ``path`` is ``folder`` or is below it. The parts of ``folder`` can be patterns."""
    return len(folder) <= len(path) and all(map(_fits, path, folder))


class Install:
    """One installed repository and the paths Kory Source put in it."""

    def __init__(self, root: Path):
        self.root = str(root)
        self.parts = [part for part in self.root.split("/") if part]
        copy, merged = state.shared_files(root)
        # A server entry the installer did not write is the repository's own.
        written = state.lock_record(root)["entries"]
        self.written = written
        self.merged = {p: k for p, k in merged.items() if p in written or not k.startswith("mcp-")}
        self.files = {*copy, state.LOCK}
        # A shared link to a folder gives its files a second path, and a pattern can use it.
        for link in copy:
            if (root / link).is_symlink():
                real = os.path.normpath(
                    os.path.join(os.path.dirname(link), os.readlink(root / link))
                )
                self.files |= {
                    link + path[len(real) :] for path in copy if path.startswith(real + "/")
                }
        self.folders = {
            parent
            for path in [*self.files, *self.merged]
            for parent in map(str, Path(path).parents)
            if parent != "."
        }

    def owns(self, relative: str) -> bool:
        if "__pycache__" in relative.split("/"):
            return False
        inside = any(relative.startswith(folder + "/") for folder in state.OWNED_DIRS)
        return inside or relative in self.files

    def hits(self, relative: str, mode: str) -> str | None:
        """The protected path that ``mode`` on ``relative`` would damage."""
        if mode.startswith("find:"):
            names = [n for n in mode[5:].split("\n") if n]
            for path in sorted([*self.files, *self.merged]):
                under = relative == "." or path == relative or path.startswith(relative + "/")
                name = os.path.basename(path)
                if under and (not names or any(fnmatch.fnmatch(name, n) for n in names)):
                    return path
            return None
        if relative != "." and self.owns(relative):
            return relative
        if mode == "chmod-tree":
            folder = [] if relative == "." else relative.split("/")
            return next((p for p in sorted(self.files) if _covers(folder, p.split("/"))), None)
        known = set(self.files)
        if mode in ("remove", "write"):
            known |= set(self.merged)
        if mode == "remove":
            known |= self.folders
        parts = relative.split("/")
        for path in sorted(known):
            other = path.split("/")
            if len(other) == len(parts) and all(map(fnmatch.fnmatchcase, other, parts)):
                return path
        return None


def _installs(path: str, cache: dict[str, Install | None]) -> list[tuple[Install, str]]:
    """Each installed repository ``path`` is in, with the path inside it."""
    found = []
    for spelling in dict.fromkeys((os.path.normpath(path), os.path.realpath(path))):
        for parent in [Path(spelling), *Path(spelling).parents]:
            key = str(parent)
            if key not in cache:
                protected = state.is_installed(parent) and not state.is_source(parent)
                try:
                    cache[key] = Install(parent) if protected else None
                except (OSError, ValueError):
                    cache[key] = None
            if install := cache[key]:
                found.append((install, os.path.relpath(spelling, key)))
    return found


def _restores(kind: str, after: str | None, written: object) -> bool:
    """Whether ``after`` holds the Kory Source part as the installer wrote it."""
    try:
        return after is not None and state.owned_digest(state.owned(kind, after)) == written[1]
    except (IndexError, TypeError, ValueError):
        return False


def _full(path: str, cwd: str) -> str:
    return os.path.join(cwd, os.path.expanduser(path.replace("file://", "", 1)))


def _read(path: str | Path) -> str:
    # A byte that is not UTF-8 stays in the text as a mark, so the rest is still checked.
    return Path(path).read_text("utf-8", "surrogateescape")


def _after(edit: Edit, text: str, cwd: str) -> str | None:
    """What ``edit`` leaves in a file that holds ``text``, or None when it cannot be worked out."""
    if edit.source is None:
        return edit.apply(text)
    try:
        return edit.apply(_read(_full(edit.source, cwd)))
    except OSError:
        return None


def _check_edit(edit: Edit, cwd: str, cache: dict) -> str | None:
    path = _full(edit.path, cwd)
    for install, relative in _installs(path, cache):
        if install.owns(relative):
            return f"{relative} is a shared Kory Source file. {ADVICE}"
        kind = install.merged.get(relative)
        if kind is None:
            continue
        if edit.removes:
            return f"{relative} holds Kory Source entries, and this deletes it. {ADVICE}"
        try:
            text = _read(Path(install.root) / relative)
        except OSError:
            continue
        damaged = re.search("[\\udc80-\\udcff]", text) is not None
        written = install.written.get(relative)
        after = _after(edit, text, cwd)
        if damaged and _restores(kind, after, written):
            continue
        try:
            before = state.owned(kind, text)
        except ValueError:
            if kind != "mcp-toml" and not damaged:
                continue
            # Our part is already changed or unreadable. Only an edit that restores it may run.
            if _restores(kind, after, written):
                continue
            if kind != "mcp-toml":
                return (
                    f"{relative} holds bytes that are not UTF-8, so its Kory Source entries cannot "
                    f"be read, and this edit does not restore them. {ADVICE}"
                )
            return (
                f"{relative} no longer defines the Kory Source server as installed, and this edit "
                f"does not restore it. Take out what was added around the marked block. {ADVICE}"
            )
        if before is None:
            continue
        if after is None:
            # The edit does not match the file as read here, so judge it by the text it replaces.
            # A move replaces all of the file.
            marks = [state.HOOK_MARK, state.BEGIN, state.END]
            marks += [state.SERVER] if kind.startswith("mcp-") else []
            kept = edit.source is None and not any(m in edit.replaced for m in marks)
        else:
            try:
                kept = state.owned(kind, after) == before
            except ValueError:
                kept = False
        if not kept:
            return (
                f"This edit changes or removes the Kory Source entries in {relative}, or leaves the "
                f"file unreadable. The rest of the file is yours to edit. {ADVICE}"
            )
    return None


def _check_command(command: str, cwd: str, cache: dict) -> str | None:
    here = _installs(cwd, cache)
    root = here[0][0].root if here else None
    try:
        writes = operations(command, cwd, root)
    except EvalDirectoryLimit:
        return (
            "The shared-file guard found too many possible directory changes inside eval. "
            "Split the command into smaller shell calls so it can check each one."
        )
    for mode, raw, folder in writes:
        for path in _braces(raw):
            full = os.path.join(folder, path)
            if UNKNOWN in full:
                # Only the end of the path is known. Compare that part with this repository,
                # with and without the known end of the folder.
                ends = {text.rsplit(UNKNOWN, 1)[-1].strip("/") for text in (path, full)}
                targets = [(i, os.path.normpath(end)) for i, _ in here for end in ends if end]
                if mode == "chmod-tree":
                    # Such as "$BUILD/.": nothing says that it is this repository.
                    targets = [target for target in targets if target[1] != "."]
            else:
                fixed = _GLOB.split(full, maxsplit=1)[0] if _GLOB.search(full) else full
                targets = [
                    (install, os.path.relpath(os.path.normpath(full), install.root))
                    if fixed != full
                    else (install, relative)
                    for install, relative in _installs(fixed, cache)
                ]
                if mode == "chmod-tree":
                    # A folder above a repository holds its files too. A pattern there can also
                    # lead into the repository, such as "../re*/.agents".
                    for spelling in (os.path.normpath(full), os.path.realpath(full)):
                        parts = [part for part in spelling.split("/") if part]
                        targets += [
                            (install, "/".join(parts[len(install.parts) :]) or ".")
                            for install, _ in here
                            if all(map(_fits, install.parts, parts))
                        ]
            for install, relative in targets:
                if hit := install.hits(relative, mode):
                    note = "" if hit not in install.merged else " Use an edit tool for your part."
                    return f"This command would change or remove {hit}.{note} {ADVICE}"
    return None


def check(payload: Payload, cwd: str) -> str | None:
    """What this tool call does to the installed files, or None."""
    cache: dict[str, Install | None] = {}
    for edit in payload.edits:
        if reason := _check_edit(edit, payload.cwd or cwd, cache):
            return reason
    command = payload.command
    if command and not command.startswith("*** Begin Patch"):
        return _check_command(command, payload.command_cwd or cwd, cache)
    return None
