"""What Kory Source installs in a repository, and whether it is intact.

``files.json`` names every shared file. ``copy`` paths belong to Kory Source
whole. ``merge`` paths belong to the repository, and Kory Source owns only its
own hook entries or its marked section in them. An installed repository also has
``installed.json``, which the installer writes: the hash of everything it put
there. The Kory Source repository holds the originals and has no such file.

The installer and the hooks share this module. It needs only Python 3.9, so it
runs on a stock macOS ``python3``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

HOOK_DIR = ".agents/hooks/kory-source"
OWNED_DIRS = (HOOK_DIR, ".agents/plugins/kory-source")
LIST = HOOK_DIR + "/files.json"
LOCK = HOOK_DIR + "/installed.json"
INSTALLER = "scripts/install_shared_tooling.py"
# Every hook entry Kory Source owns runs this file, in every client's format.
HOOK_MARK = "hooks/kory-source/hook.py"
HOOK_NAME = "kory-source"
BEGIN = "<!-- kory-source:begin -->"
END = "<!-- kory-source:end -->"
KINDS = ("hooks", "named-hooks", "section")


class StateError(ValueError):
    """A shared file or settings file that cannot be read safely."""


def _unique(pairs: list) -> dict:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise StateError("the same key appears twice")
    return found


def load_json(text: str) -> dict:
    try:
        value = json.loads(text, object_pairs_hook=_unique)
    except StateError:
        raise
    except ValueError as exc:
        raise StateError(f"it is not valid JSON ({exc})") from exc
    if not isinstance(value, dict):
        raise StateError("it does not hold a JSON object")
    return value


def shared_files(root: Path) -> tuple[list[str], dict[str, str]]:
    """The ``copy`` paths and the ``merge`` paths with their kinds."""
    data = load_json((root / LIST).read_text(encoding="utf-8"))
    copy, merge = data.get("copy"), data.get("merge")
    if not isinstance(copy, list) or not isinstance(merge, dict):
        raise StateError(f"{LIST} needs a `copy` list and a `merge` object")
    for path in [*copy, *merge]:
        parts = path.split("/") if isinstance(path, str) else [""]
        if any(part in ("", ".", "..") for part in parts) or parts[0] == ".git":
            raise StateError(f"{LIST} names an unsafe path: {path!r}")
    for path, kind in merge.items():
        if kind not in KINDS:
            raise StateError(f"{LIST} gives {path} an unknown kind: {kind!r}")
    return copy, merge


def is_source(root: Path) -> bool:
    """Whether ``root`` is the Kory Source repository, which holds the originals."""
    return (root / INSTALLER).is_file() and not (root / LOCK).exists()


def is_installed(root: Path) -> bool:
    return (root / LIST).is_file() or (root / LOCK).is_file()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str | None:
    """The hash of a file or of a link's target, or None when it is missing."""
    try:
        if path.is_symlink():
            return digest(b"link:" + os.readlink(path).encode())
        return digest(path.read_bytes())
    except OSError:
        return None


def is_ours(handler: object) -> bool:
    return isinstance(handler, dict) and HOOK_MARK in str(handler.get("command", ""))


def section_span(text: str) -> tuple[int, int] | None:
    """Where the marked section starts and ends, or None when there is none."""
    begins = [m.start() for m in re.finditer(re.escape(BEGIN), text)]
    ends = [m.end() for m in re.finditer(re.escape(END), text)]
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1 or begins[0] > ends[0]:
        raise StateError(f"it needs exactly one {BEGIN} line followed by one {END} line")
    return begins[0], ends[0]


def owned(kind: str, text: str) -> object:
    """The Kory Source part of a merged file, or None when it has none."""
    if kind == "section":
        span = section_span(text)
        return text[span[0] : span[1]].replace("\r\n", "\n") if span else None
    data = load_json(text)
    if kind == "named-hooks":
        return data.get(HOOK_NAME)
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise StateError("its `hooks` value is not an object")
    found: dict = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise StateError(f"its `hooks.{event}` value is not a list")
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            ours = [h for h in handlers if is_ours(h)] if isinstance(handlers, list) else []
            if ours:
                found.setdefault(event, []).append({**group, "hooks": ours})
    return found or None


def owned_digest(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True).encode())


def problems(root: Path) -> list[str]:
    """Shared files that are missing, or differ from what the installer last wrote."""
    if is_source(root) or not is_installed(root):
        return []
    try:
        lock = load_json((root / LOCK).read_text(encoding="utf-8"))
        files, entries = dict(lock["files"]), dict(lock["entries"])
    except FileNotFoundError:
        return [f"{LOCK} is missing"]
    except (OSError, KeyError, TypeError, ValueError):
        return [f"{LOCK} cannot be read"]
    found = []
    for path, expected in sorted(files.items()):
        actual = file_digest(root / path)
        if actual is None:
            found.append(f"{path} is missing")
        elif actual != expected:
            found.append(f"{path} is not the installed version")
    for path, (kind, expected) in sorted(entries.items()):
        try:
            value = owned(kind, (root / path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            value = None
        except (OSError, ValueError):
            found.append(f"{path} cannot be read")
            continue
        if value is None:
            found.append(f"{path} has no Kory Source entries")
        elif owned_digest(value) != expected:
            found.append(f"the Kory Source entries in {path} are not the installed version")
    return found
