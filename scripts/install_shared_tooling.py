#!/usr/bin/env python3
"""Install the shared Kory Source hooks, skills and rules into a repository.

    python3 scripts/install_shared_tooling.py --target /path/to/repository

The originals live in this repository at the paths they are installed to, and
``.agents/hooks/kory-source/files.json`` names them. Nothing else is copied. In
settings files and ``AGENTS.md`` only the Kory Source entries change. A second
run changes nothing, and a run on this repository only checks the originals.

A repository's own Kory Source server entry stays as it is, and none is added beside it.

Every file is read and checked before the first one is written, so a refused
install leaves the target as it was.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
SKILL_DIRS = (".claude/skills/", ".agents/skills/")
sys.dont_write_bytecode = True
sys.path.insert(0, str(SOURCE / ".agents/hooks/kory-source"))

import install_state as state  # noqa: E402


class InstallError(Exception):
    """A reason to install nothing."""


def _read(path: Path) -> str | None:
    # Bytes, so a repository's own line endings survive the round trip.
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise InstallError(f"{path}: cannot be read ({exc})") from exc


def _dump(data: dict, like: str | None) -> str:
    """JSON in the indentation of the text it replaces."""
    found = re.search(r"\n([ \t]+)\S", like or "")
    indent = found.group(1) if found else "  "
    text = json.dumps(data, indent=indent, ensure_ascii=False) + "\n"
    return text.replace("\n", "\r\n") if like and "\r\n" in like else text


def _merge_section(kind: str, body: str, ours: str) -> str:
    span = state.section_span(body, kind)
    if span and body[span[0] : span[1]].replace("\r\n", "\n") == ours:
        return body
    eol = "\r\n" if "\r\n" in body else "\n"
    section = ours.replace("\n", eol)
    if span:
        return body[: span[0]] + section + body[span[1] :]
    body = body.rstrip("\r\n")
    return (body + eol * 2 if body else "") + section + eol


def merge(kind: str, text: str | None, ours: object) -> str:
    """``text`` with its Kory Source part replaced by ``ours`` and nothing else changed."""
    if kind == "mcp-toml":
        merged = _merge_section(kind, text or "", str(ours))
        state.owned(kind, merged)  # Refuses when the rest of the file changes the server.
        return merged
    if text is not None and text.strip() and state.owned(kind, text) == ours:
        return text
    if kind == "section":
        return _merge_section(kind, text or "", str(ours))
    data = state.load_json(text) if text and text.strip() else {}
    if kind == "named-hooks":
        data[state.HOOK_NAME] = ours
        return _dump(data, text)
    if kind == "mcp-json":
        data.setdefault("mcpServers", {})[state.SERVER] = ours
        return _dump(data, text)
    hooks = data.setdefault("hooks", {})
    for event in list(hooks):
        kept = []
        for group in hooks[event]:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list) or not any(map(state.is_ours, handlers)):
                kept.append(group)
            elif rest := [h for h in handlers if not state.is_ours(h)]:
                kept.append({**group, "hooks": rest})
        if kept or event in ours:
            hooks[event] = kept
        elif hooks[event]:
            del hooks[event]
    for event, groups in ours.items():
        hooks.setdefault(event, []).extend(groups)
    return _dump(data, text)


def originals() -> tuple[list[str], dict[str, tuple[str, object]]]:
    """The shared paths and entries of this repository, checked for completeness."""
    copy, merged = state.shared_files(SOURCE)
    for path in copy:
        if state.file_digest(SOURCE / path) is None:
            raise InstallError(f"{path} is listed in {state.LIST} but is missing")
    # A shared skill is shared whole: a file missing from the list would never be installed.
    skills = {"/".join(p.split("/")[:3]) for p in copy if p.startswith(".claude/skills/")}
    present = {
        file.relative_to(SOURCE).as_posix()
        for folder in (*state.OWNED_DIRS, *skills)
        for file in (SOURCE / folder).rglob("*")
        if (file.is_file() or file.is_symlink()) and "__pycache__" not in file.parts
    }
    if extra := sorted(present - set(copy)):
        raise InstallError(f"not listed in {state.LIST}: {', '.join(extra)}")
    entries = {}
    for path, kind in merged.items():
        text = _read(SOURCE / path)
        value = state.owned(kind, text) if text is not None else None
        if value is None:
            raise InstallError(f"{path} has no Kory Source entries to share")
        entries[path] = (kind, value)
    return copy, entries


def _check_toml(path: str, text: str) -> None:
    try:
        import tomllib
    except ImportError:  # Before Python 3.11. The entry itself is still checked.
        return
    try:
        tomllib.loads(text)
    except ValueError as exc:
        raise InstallError(f"{path}: it is not valid TOML ({exc})") from exc


def _inside(target: Path, path: str) -> Path:
    """The file to write for ``path``. A folder link must not lead out of the target."""
    file = target / path
    if target not in Path(os.path.realpath(file)).parents:
        raise InstallError(f"{path} leads outside {target}")
    return file


def _ignored(target: Path, paths: list[str]) -> list[str]:
    found = subprocess.run(
        ["git", "-C", str(target), "check-ignore", "--", *paths],
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode not in (0, 1):
        raise InstallError(f"git could not check {target}: {found.stderr.strip()}")
    return found.stdout.splitlines()


def install(target: Path) -> list[str]:
    """Install into ``target`` and return the paths that changed."""
    target = target.resolve()
    copy, entries = originals()
    if target == SOURCE:
        return []
    if not (target / ".git").exists():
        raise InstallError(f"{target} is not the top folder of a git checkout")
    if state.is_source(target):
        raise InstallError(f"{target} holds the originals; run its own copy of this script")
    old_lock = _read(_inside(target, state.LOCK))
    old = state.lock_record(target)
    source = state.source_digest(SOURCE, copy, entries)
    address = entries[state.MCP_FILE][1]["url"]
    for path, (kind, _) in list(entries.items()):
        text = _read(_inside(target, path)) or ""
        if not kind.startswith("mcp-") or not text.strip() or path in old["entries"]:
            continue
        try:
            # A server that no earlier install wrote is the repository's own, and stays.
            marked = kind == "mcp-toml" and state.section_span(text, kind)
            if not marked and state.has_server(kind, text, address):
                del entries[path]
        except ValueError as exc:
            raise InstallError(f"{path}: {exc}") from exc
    if ignored := _ignored(target, [*copy, *entries, state.LOCK]):
        raise InstallError(
            "git ignores these paths, so nobody else would get them. Un-ignore them first: "
            + ", ".join(ignored)
        )

    writes: dict[str, str] = {}
    for path, (kind, ours) in entries.items():
        # A link such as AGENTS.md -> docs/agents.md stays a link, and its file is updated.
        text = _read(_inside(target, path))
        try:
            merged = merge(kind, text, ours)
        except ValueError as exc:
            raise InstallError(f"{path}: {exc}") from exc
        if kind == "mcp-toml":
            _check_toml(path, merged)
        if merged != text:
            writes[path] = merged

    lock = {
        "entries": {p: [kind, state.owned_digest(ours)] for p, (kind, ours) in entries.items()},
        "files": {p: state.file_digest(SOURCE / p) for p in copy},
        "mcp_url": address,
        "source": source,
    }
    lock_text = json.dumps(lock, indent=2, sort_keys=True) + "\n"
    if lock_text != old_lock:
        writes[state.LOCK] = lock_text
    copies = [p for p in copy if state.file_digest(target / p) != lock["files"][p]]
    if own := _own_skills(target, copies, old["files"]):
        raise InstallError(
            "this repository has its own skills at these paths, and an install would replace "
            f"them: {', '.join(own)}. Rename or remove them first"
        )
    for path in copies:
        if (target / path).is_dir() and not (target / path).is_symlink():
            raise InstallError(f"{path} is a folder in {target}")
        _inside(target, str(Path(path).parent / ".kory-source"))
    retired = _retired(target, old["files"], set(copy))

    for path in copies:
        original, file = SOURCE / path, target / path
        file.parent.mkdir(parents=True, exist_ok=True)
        if file.is_symlink() or file.exists():
            file.unlink()
        if original.is_symlink():
            file.symlink_to(os.readlink(original))
        else:
            file.write_bytes(original.read_bytes())
            file.chmod(0o755 if os.access(original, os.X_OK) else 0o644)
    for path in retired:
        (target / path).unlink()
    for path, text in writes.items():
        file = target / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(text.encode("utf-8"))
    return sorted([*copies, *retired, *writes])


def _own_skills(target: Path, copies: list[str], installed: dict[str, str]) -> list[str]:
    """Skills of the repository itself that an install would overwrite."""
    found = set()
    for path in copies:
        if not path.startswith(SKILL_DIRS) or path in installed:
            continue
        # A skills folder that is itself a link would make a shared link point at itself.
        folder = target / Path(path).parent
        if os.path.lexists(target / path) or (
            (SOURCE / path).is_symlink() and Path(os.path.realpath(folder)) != folder
        ):
            found.add("/".join(path.split("/")[:3]))
    return sorted(found)


def _retired(target: Path, files: dict[str, str], current: set[str]) -> list[str]:
    """Files an earlier install wrote, unchanged since, that are no longer shared."""
    found = []
    for path, expected in files.items():
        if path in current or ".." in Path(path).parts or Path(path).is_absolute():
            continue
        if state.file_digest(target / path) == expected:
            _inside(target, str(Path(path).parent / ".kory-source"))
            found.append(path)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--target", type=Path, default=Path.cwd(), help="repository to install in")
    args = parser.parse_args(argv)
    try:
        changed = install(args.target)
    except (InstallError, state.StateError, OSError) as exc:
        print(f"Nothing installed: {exc}", file=sys.stderr)
        return 1
    print("\n".join(f"updated {path}" for path in changed) or "Nothing to change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
